"""Platform self-update — fetch one reviewed release and merge final source trees.

``/data/platform`` is a real ``git clone`` of the canonical repo; uvicorn serves
its backend directly (``cd /data/platform/backend && uvicorn app.main:app``).
Local ``main`` contains the exact accepted upstream commit (recorded by the
``upstream`` marker branch) plus local changes. An explicit update compares
the final local and reviewed upstream trees once, then records their resolved
net local delta as one linear commit on the reviewed target.
Owner Apply pins the exact target returned by the review plan; backend changes
then need a restart to load. Startup recovers interrupted work and runs the
installed source, without fetching or selecting another release.

Historical local commits are not replayed: many may be obsolete copies of
changes already merged upstream. Reviewed equivalence anchors can improve the
single merge base; any residual conflict is resolved once in an isolated
worktree. The old local tip stays reachable under a pre-update ref for undo.

The reconcile is built to be non-destructive above all else:

1. ``/data/platform`` holds the SERVED backend, so a reconcile must never leave a
   half-applied tree. A merge conflict stays in the candidate worktree (the
   old, working code keeps serving) and is surfaced for a resolver; a crash
   mid-reconcile is detected on the next boot and reset before anything else
   runs. Legacy interrupted merges and rebases are still cleaned up too.

2. Local edits are NEVER lost. Uncommitted working-tree edits ride through the
   update as a transient commit, merge onto the result separately, and return
   to the working tree afterwards. A resolver's answer is just one more input
   to the same final-tree merge: live edits made while it was parked merge
   with it, and any overlap parks again. A conflict or an import-broken result
   rolls the served tree back to exactly the owner's edits.

3. A clean merge can still produce a tree that fails to import (e.g. upstream
   deleted a module a local edit still imports). A post-merge import probe
   catches that and rolls back to the previous served commit rather than
   serving a broken tree.

Availability is an EXACT ancestry check, not a sha-string compare: an update is
available iff the configured target is NOT already an ancestor of local ``main`` — the
same ``git merge-base --is-ancestor`` model ``app_git`` uses for an app. This
module reuses ``app_git``'s isolated git env and ``commit_local`` engine; it does
NOT carry forward the old baked-floor machinery (recording a baked tree onto
``upstream``), which fought the clone model.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import fcntl
import hashlib
import importlib.metadata
import json
import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, Literal, NamedTuple, NotRequired, TypedDict

from sqlalchemy.orm import Session

try:
  from packaging.markers import (
    InvalidMarker, Marker, UndefinedComparison, UndefinedEnvironmentName, default_environment,
  )
  from packaging.specifiers import InvalidSpecifier, SpecifierSet
  from packaging.version import InvalidVersion, Version
except ImportError:  # only a transitive dependency; pip vendors the same library
  from pip._vendor.packaging.markers import (
    InvalidMarker, Marker, UndefinedComparison, UndefinedEnvironmentName, default_environment,
  )
  from pip._vendor.packaging.specifiers import InvalidSpecifier, SpecifierSet
  from pip._vendor.packaging.version import InvalidVersion, Version

from app import (
  app_git, local_change_tests, platform_activation, platform_channel,
  removed_references, runtime_provenance,
)
from app.platform_activation import PlatformActivationImpact
from app.restart_util import run_candidate_startup_check


log = logging.getLogger(__name__)

PLATFORM_REPO = Path("/data/platform")
# The served backend — the import probe's cwd, so ``import app.main`` resolves
# from the clone exactly as the uvicorn exec does.
PLATFORM_BACKEND = PLATFORM_REPO / "backend"

# Runtime marker files. Each is a transient signal, never user data (they are
# gitignored out of the outer ``/data`` repo in entrypoint.sh).
UPGRADE_FLAG = Path("/data/.platform-upgrade-available")
# Durable activation remainder.  The historical filename is retained so old
# images keep ignoring it and a rolling upgrade never invents another marker.
# Legacy content was a bare restart SHA; current content is a JSON target+paths
# record that can survive a server restart when host/image work is still due.
RESTART_NEEDED_FLAG = Path("/data/.platform-restart-needed")
ACTIVATION_V2_CUTOVER_RECEIPT = Path("/data/.platform-activation-v2")
# Written by entrypoint.sh before uvicorn starts. These identify the backend
# tree the current Python process actually imported, which can differ from the
# on-disk clone after an agent edits /data/platform.
SERVING_SOURCE_FILE = Path("/tmp/serving-source")
SERVING_SHA_FILE = Path("/tmp/serving-sha")
# Persist a conflict so Settings keeps showing it across reloads (the merge is
# aborted, so no git state alone can signal it). Records the target sha + paths.
CONFLICT_FLAG = Path("/data/.platform-conflict")
# Resolver identity retained through prepared/swapped activation, not a second update marker.
def _completed_resolver_path(repo: Path) -> Path:
  return repo / ".git" / "mobius-update-resolver.json"
# Persist that the last reconcile could not refresh origin. Deploy verification
# treats this as an explicit exemption from the freshness assertion; the next
# successful fetch clears it.
OFFLINE_FLAG = Path("/data/.platform-offline")
# A text-clean merge whose result failed the import probe was rolled back to the
# previous served commit. Records the target sha + the import error so Settings
# can show "rolled back — needs repair" rather than silently staying "up to
# date".
ROLLED_BACK_FLAG = Path("/data/.platform-rolled-back")
# Transient crash-safety marker written immediately before reconcile mutates the
# served tree. If the boot subprocess is SIGKILLed mid-merge/probe/rollback, the
# post-timeout boot guard uses this sha to restore the last committed served tip
# before uvicorn imports anything.
RECONCILE_PRE_FLAG = Path("/data/.platform-reconcile-pre")
# A filesystem lock shared by the startup recovery subprocess and the running
# uvicorn's Apply path. It MUST be a real flock (not an asyncio.Lock): the boot
# reconcile runs in a throwaway ``python3 -c`` process, so an in-process lock
# could not serialise it against uvicorn.
RECONCILE_LOCK = Path("/data/.platform-reconcile.lock")
# Durable, browser-safe phase record. Unlike the old process-only dictionary,
# this is visible when status/progress requests land on another worker.
UPDATE_PROGRESS_PATH = Path("/data/.platform-update-progress.json")
# One update prepared on a frozen copy and not yet fully in place. The live
# checkout keeps serving its current source until the next shutdown swaps the
# checked update in; boot then merges edits made on the old source meanwhile
# back on top. See ``prepare``/``swap_in_prepared_update``/``complete_platform_swap``.
PREPARED_UPDATE_PATH = Path("/data/.platform-prepared-update.json")
_PREPARED_REF = "refs/mobius/update-prepared"
# The live state saved at the swap: the previous version plus late edits. The
# boot script returns to it if the swapped-in version fails its startup check.
_LATE_REF = "refs/mobius/update-late"
# Edits made on an image-requiring update before its image was rolled back.
# The boot transaction keeps them here instead of discarding them; they may
# need the rolled-back image's packages, so they are never merged back
# automatically.
_SET_ASIDE_PREFIX = "refs/mobius/platform-set-aside"
# Written by the image entrypoint once this boot's own boot transaction
# (``app.platform_boot``) succeeded; it holds that transaction's protocol.
BOOT_TRANSACTION_MARKER = Path("/tmp/platform-boot-transaction")
# The prepared-update record and boot-transaction semantics an image's boot
# understands. An image may be asked to activate or revert a record written by
# newer served code (it is the rollback image), so served code prepares an
# image-requiring update only for a running image with its own protocol, and
# the boot refuses a record from a newer protocol. The number lives in an
# image-owned file, so a release that advances it needs a new image and only an
# image that understands it can ever swap it in. Advance it with any change an
# older image's boot would misread.
BOOT_PROTOCOL = int(
  (Path(__file__).resolve().parents[1] / "runtime" / "boot-protocol")
  .read_text(encoding="utf-8").strip()
)
# Container-local: survives a server restart but never claims a replacement
# image inherited packages installed in the previous container.
DEPENDENCY_RECEIPT_PATH = Path("/tmp/mobius-dependency-inputs.json")
# Fresh images link the editable clone to the baked dependency tree so ordinary
# frontend builds do not copy hundreds of megabytes into /data.  npm ci treats
# a node_modules symlink as the tree to clean, though, and the baked target is
# intentionally root-owned.  Dependency-changing updates therefore detach
# this one known bootstrap link lazily, just before the first mutable install.
BAKED_FRONTEND_NODE_MODULES = Path("/app/shell-src/node_modules")
# Actual boot source, independent of the mutable served checkout. Older image
# input records omitted its modules; _image_runs verifies those missing keys
# against both these protected bytes and the frozen image commit.
BAKED_PLATFORM_REPO = Path("/app/platform-baked")

UPSTREAM_BRANCH = "upstream"
LOCAL_BRANCH = "main"
DEFAULT_TARGET_REF = "origin/main"
OWNER_UPDATE_FETCH_REFSPEC = (
  "+refs/heads/main:refs/remotes/origin/main"
)
# The Stable channel follows finished releases of this branch. Only a check on
# that channel fetches it; a clone that never followed Stable has no such ref.
_STABLE_BRANCH_HEAD = "refs/heads/stable"
_STABLE_BRANCH_REF = "refs/remotes/origin/stable"
_STABLE_FETCH_REFSPEC = f"+{_STABLE_BRANCH_HEAD}:{_STABLE_BRANCH_REF}"
# The newest finished Stable release as of the last check on that channel: the
# Stable counterpart of the fetched ``origin/main``, read fetch-free by status.
# A check moves it only to a commit it proved, and names that release's
# version with the one ref it keeps under the prefix.
_STABLE_RELEASE_REF = "refs/mobius/stable-release"
_STABLE_VERSION_PREFIX = "refs/mobius/stable-version/"
# The digest of the image that release proved, as the one ref under the prefix
# whose name is the digest's hex, pointing at the release commit.
_STABLE_IMAGE_PREFIX = "refs/mobius/stable-image/"
# The side a parked conflict merges in may be a synthetic commit (a resolver's
# earlier answer or a clean committed candidate). Keep the one parked side
# reachable while it waits; the next park overwrites it.
_CONFLICT_RIGHT_REF = "refs/mobius/platform-conflict-right"
# Git's merge of the parked inputs, which the resolver checks its answer
# against; a tree no commit holds, so it is kept reachable the same way.
_CONFLICT_MERGED_REF = "refs/mobius/platform-conflict-merged"
# The local commit chain most recently replaced by a net-tree update.
_PRE_UPDATE_REF = "refs/mobius/platform-pre-update"

# The platform tree is larger than an app but still small; a git op slower than
# this is wedged, not busy. Fetch gets its own (network-bound) budget.
_GIT_TIMEOUT = 120
_FETCH_TIMEOUT = 120
# The candidate worktree an update reconciles the final trees in. It lives inside
# the clone's own git directory so neither the outer ``/data`` safety repo nor
# the platform tree ever sees it as content, and a conflicting merge can stay
# parked there for a resolver without touching the served checkout.
_OVERLAY_CANDIDATE_DIRNAME = "mobius-overlay-candidate"
# Hook installation only copies a handful of local files and updates one
# repo-local config value. A long run is a wedged filesystem/process, not work.
_HOOK_INSTALL_TIMEOUT = 15
_HOOK_MAX_BYTES = 1_000_000
_HOOK_SOURCES = (
  ("scripts/pre-commit.sh", "pre-commit"),
  ("scripts/githooks/pre-push", "pre-push"),
  ("scripts/frontend-deps.sh", "frontend-deps.sh"),
  ("scripts/check-frontend-deps.mjs", "check-frontend-deps.mjs"),
  ("scripts/wt-npm.sh", "wt-npm.sh"),
)

# Update-preview payload bounds. A whole-platform deploy can carry a huge diff;
# the review sheet renders the file summary (always small) by default and the raw
# diff only on demand, so cap the diff bytes on the wire and flag truncation. The
# commit list is capped too — a normal deploy is a handful, and the sheet lists
# them, not paginates.
MAX_PREVIEW_DIFF_CHARS = 200_000
_PREVIEW_COMMIT_LIMIT = 100
# Bound on any error excerpt persisted to a flag or published to Settings. Tails
# keep a traceback's or pip/npm's final lines, where the cause is.
_ERROR_EXCERPT_CHARS = 2000

# Serialise Apply in-process (uvicorn is single-worker; belt-and-braces against a
# double-click racing two reconciles). The cross-process guard is RECONCILE_LOCK.
_APPLY_LOCK = asyncio.Lock()
_PROGRESS_LOCK = threading.Lock()


class PlatformUpdatePhase(str, Enum):
  """Observable phases of the one active owner-triggered update operation."""

  IDLE = "idle"
  PREPARING = "preparing"
  FETCHING = "fetching"
  RECONCILING = "reconciling"
  # Local-change tests can run for many minutes; a phase of their own keeps a
  # healthy update from looking stuck on the merge step.
  TESTING = "testing"
  VALIDATING = "validating"
  BUILDING = "building"
  FINALIZING = "finalizing"
  COMPLETE = "complete"
  BLOCKED = "blocked"
  FAILED = "failed"


class PlatformUpdateProgress(TypedDict):
  """Response shape for ``GET /api/platform/update-progress``.

  The durable record makes Apply observable across workers and browser reloads;
  its terminal result remains available after a server restart.
  """

  plan_id: str | None
  target_sha: str | None
  # The reviewed image for ``target_sha`` on a managed deployment, so Finish
  # can still name it after a newer release is published.
  image_digest: str | None
  phase: str
  active: bool
  error: str | None
  updated_at: float
  # Which owner-triggered operation the record describes. ``overlay_finish``
  # finishes one parked resolution (``finish_platform_overlay_update``); its
  # ``plan_id`` is the operation id that binds the frozen parked merge and the
  # exact staged answer, not a review plan.
  operation: NotRequired[Literal["apply", "overlay_finish"]]
  # An overlay finish's outcome once it ended: ``prepared``, ``updated``,
  # ``conflict`` or ``rolled_back``. None while it runs and when it failed.
  result: NotRequired[str | None]


class UnfinishedUpdate(TypedDict):
  """The one update that must finish before another starts.

  ``resolve``: it is parked in the isolated candidate for a resolver.
  ``finish``: it installed, and its container replacement is still owed, so
  its source would otherwise keep running on the old image. A pending
  restart alone does not count: several updates may share one restart.
  ``settling``: its new image is running it, and the controller has not yet
  confirmed that replacement, which it can still roll back.
  """

  target_sha: str
  stage: Literal["resolve", "finish", "settling"]
  # What finishing takes: a container replacement, or just a restart.
  # ``settling`` takes nothing: its replacement is being confirmed.
  action: Literal["replace", "restart", "none"]
  # Prepared but not yet in place: dropping it changes nothing live.
  cancellable: bool
  # Set by ``with_update_stall`` when nothing has moved it for a while.
  stalled: NotRequired[StalledUpdate]


class StalledUpdate(TypedDict):
  """An unfinished update that nothing is moving forward (``detect_update_stall``).

  ``episode`` identifies this stall: new progress starts another one, which
  is notified again.
  """

  since: str
  idle_hours: float
  reason: Literal["resolver_idle", "resolver_missing", "restart_blocked"]
  resolver_chat_id: str | None
  remaining_paths: list[str]
  actions: list[Literal["resume", "retry", "cancel"]]
  episode: str


_UPDATE_PROGRESS = PlatformUpdateProgress(
  plan_id=None,
  target_sha=None,
  image_digest=None,
  phase=PlatformUpdatePhase.IDLE.value,
  active=False,
  error=None,
  updated_at=0.0,
  operation="apply",
  result=None,
)
_OVERLAY_FINISH = "overlay_finish"
_OVERLAY_FINISH_RESULTS = frozenset({"prepared", "updated", "conflict", "rolled_back"})


class PlatformUpdateError(RuntimeError):
  """A platform update could not proceed (carries a short machine code)."""


class PlatformUpdateState(str, Enum):
  """User-visible state for the platform updater."""

  UP_TO_DATE = "up_to_date"
  # Source is installed, but this process has not proved that it serves the
  # installed image's release. A saved marker never proves loading; HEAD does
  # only once nothing between the boot commit and it is owed activation.
  SOURCE_UNCONFIRMED = "source_unconfirmed"
  AVAILABLE = "available"
  CONFLICT = "conflict"
  RESTART_NEEDED = "restart_needed"
  ACTIVATION_NEEDED = "activation_needed"
  # A text-clean merge failed the import probe and was rolled back to the
  # previous served commit; the update needs a repair pass before it can land.
  ROLLED_BACK = "rolled_back"


class ReleaseChannelStatus(TypedDict):
  """The channel this status followed, and why it offers nothing if it waits."""

  # None: the saved choice cannot be read (``followed_channel``).
  channel: str | None
  # Stable only: the version name of the newest finished release the last
  # check proved. It is the followed release unless ``waiting`` says why not.
  version: str | None
  # Why no release is offered (``FollowedRelease.waiting``); None otherwise.
  waiting: str | None


class PlatformStatus(TypedDict):
  """Response shape for ``GET /api/platform/status``."""

  state: str
  available: bool
  needs_restart: bool
  activation: PlatformActivationImpact
  # Immutable image identity, not the revision imported by this server.
  current_build_sha: str | None
  # Served checkout revision, including the reconciled local source. A normal
  # restart can advance this without changing the image's build identity.
  served_sha: str | None
  # Containment in the served source: the captured boot commit, or the
  # checkout once everything since boot activated live. Never the upstream
  # marker. None only for unstamped development images.
  image_build_applied: bool | None
  # An available update carries the image's release, so applying it pairs them.
  update_contains_image_release: bool
  # Exact release this response compared with the served source. For a
  # self-hosted check this is the release its channel follows (the freshly
  # fetched origin/main on Main); for a managed deployment it is the verified
  # image release selected by the controller.
  checked_target_sha: str | None
  # Plain-language alias for the historical ``recorded_upstream_sha`` field.
  # This is the last successfully reconciled release, not the latest fetch.
  installed_release_sha: str | None
  recorded_upstream_sha: str | None
  # Latest fetched origin/main commit that is already contained in local main.
  # Unlike recorded_upstream_sha, this remains correct after a manual/agent
  # merge that did not run the updater's marker-maintenance path.
  contained_upstream_sha: str | None
  contained_upstream_committed_at: str | None
  # Commit timestamp (%cI) of the running image's build commit, so Settings can
  # render "Current system" in the same local zone as "Installed update" rather
  # than the image's bare UTC build date. None when that commit is not in this
  # clone's object store.
  current_build_committed_at: str | None
  # Timestamp of the most recent successful fetch represented by this status.
  # GET /status remains fetch-free; POST /check advances FETCH_HEAD first.
  upstream_checked_at: str | None
  seed_required: bool
  conflict_paths: list[str]
  # The resolver chat opened for an in-progress conflict, so Settings can link
  # the owner straight to it. None unless ``state == "conflict"`` AND the id was
  # recorded.
  conflict_chat_id: str | None
  # Backlog signal for an in-flight update: true when ``unfinished_update``
  # is pinned to a release (resolving, prepared/finishing or settling) and
  # the selected release strictly descends it. It stays false for an ordinary
  # ``available`` update with nothing in flight: that release is itself the
  # thing to apply. Settings uses it to suggest cancelling the stale update
  # and reviewing the latest instead; nothing switches automatically.
  # Fetch-free like the rest of status: reflects the last fetch.
  newer_updates_available: bool
  rollback_target_sha: str | None
  rollback_error: str | None
  # Private GC-durable work/index snapshots, including successful captures.
  # Preservation alone is not a rollback or an update requiring repair.
  recovery_refs: NotRequired[list[str]]
  # While set, Settings offers only Finish update for this exact release and
  # no newer release is offered or accepted.
  unfinished_update: UnfinishedUpdate | None
  # How much local platform work every update re-merges, by unit, and how much
  # of it the next update retires as merged (:func:`local_overlay_summary`).
  local_overlay: NotRequired[dict | None]
  # Python packages the served source declares that this image lacks. When
  # ``blocking`` restarts are refused (``restart_util.validate_restart_source``);
  # otherwise Settings shows it as a warning naming each package and its fix
  # (``platformPackageWarning``): a container update for an official-newer
  # gap, reverting the local declaration for a local one.
  restart_blocker: NotRequired[PackageGap | None]
  release_channel: NotRequired[ReleaseChannelStatus]
  # The saved changes a parked conflict is putting back (their name), so
  # Settings says "Restoring your saved changes"; None for an update's.
  restoring: NotRequired[str | None]


class PlatformApplyResult(TypedDict):
  """Response shape for ``POST /api/platform/apply``."""

  state: str
  needs_restart: bool
  activation: PlatformActivationImpact
  upstream_commit: str | None
  merge_commit: str | None
  conflict_paths: list[str]
  chat_id: str | None
  phase: str
  reconciliation: dict[str, list]
  error: str | None


class PlatformReviewedRebuild(TypedDict):
  """Validated exact target for a reviewed container replacement."""

  target_sha: str
  image_digest: str | None
  local_base_sha: str
  activation: PlatformActivationImpact
  incoming_activation: PlatformActivationImpact


class _ActivationMarker(TypedDict):
  """Validated durable activation remainder."""

  version: int
  target_sha: str
  upstream_sha: str | None
  paths: list[str]
  # Exact subset whose desired content matches ``upstream_sha`` and can
  # therefore be satisfied by the official image for that release. Local-only
  # image inputs stay outside this set and remain pending after a rebuild.
  image_paths: list[str]


class PlatformConflictResolverChatOut(TypedDict):
  """Response shape for ``POST /api/platform/conflict-resolver-chat``."""

  chat_id: str
  created: bool
  started: bool


class PlatformCommitSummary(TypedDict):
  """One incoming commit in an update preview: short sha + subject line."""

  sha: str
  subject: str


class PlatformFileChange(TypedDict):
  """One file the incoming update touches. ``insertions``/``deletions`` are None
  for a binary file (git reports ``-`` in numstat)."""

  path: str
  status: str
  insertions: int | None
  deletions: int | None


class PlatformUpdatePreview(TypedDict):
  """Response shape for ``GET /api/platform/update-preview``.

  The upstream-side changes the followed release (``_followed_release``;
  ``origin/main`` on Main) brings relative to the served clone,
  so the owner can review what a clean Apply would pull BEFORE applying. ``diff``
  is capped at :data:`MAX_PREVIEW_DIFF_CHARS`; ``files``/``commits`` stay small
  and are the compact default the review sheet renders. ``available`` means new
  source; ``actionable`` also includes finishing an already-applied update.
  Both operations bind the same immutable current/target/image review."""

  state: str
  available: bool
  actionable: bool
  operation: Literal["update", "finish", "none"]
  current_sha: str | None
  target_sha: str | None
  # Stable identity for this exact current->target review. Apply recomputes it
  # and rejects a changed local tip or substituted target instead of silently
  # installing bytes other than the ones represented by this preview.
  plan_id: str | None
  # Present for a Railway image-owned release. The review binds both the
  # source revision and the immutable GHCR manifest, so a moving `main` tag can
  # never substitute different bytes after the owner reviews the diff.
  image_digest: str | None
  # Activation introduced by this reviewed target alone. ``activation`` may
  # also include unfinished work from an already-applied release.
  incoming_activation: PlatformActivationImpact
  activation: PlatformActivationImpact
  total_commits: int
  commits_truncated: bool
  commits: list[PlatformCommitSummary]
  files: list[PlatformFileChange]
  diff: str | None
  diff_truncated: bool
  # The revision ``diff`` and ``files`` compare against, so a file left out of
  # a truncated ``diff`` can be loaded on its own (``preview_file_diff``).
  diff_base: NotRequired[str]
  conflict_paths: list[str]
  # Local image-owned changes the release's official image will not run
  # (:func:`local_image_changes`). They stay in the checkout; the update
  # reports them and never waits on them.
  local_image_paths: list[str]
  # Unchanged local copies of pull requests this release merged; Apply takes
  # the release's version of each (``app_git.without_retired_units``). The
  # Settings update review lists them; a snapshot of the old copies is pinned
  # under a ``retired-*`` set-aside ref (the newest three are kept).
  retired_paths: NotRequired[list[dict]]
  # Evidence from preparation, not a claim about later replayed edits.
  local_tests: NotRequired[dict]


@dataclass(frozen=True)
class ReconcileResult:
  """Outcome of a single :func:`reconcile_clone` pass.

  ``status`` is one of ``up_to_date`` (origin already integrated), ``updated``
  (fast-forward or merge applied and the import probe passed), ``conflict``
  (merge conflicted, aborted, serving the pre sha), ``rolled_back`` (text-clean
  merge failed the import probe, reset to the pre sha), ``offline`` (fetch
  failed — kept serving unchanged), ``skipped`` (not a reconcilable clone), or
  ``error`` (an unexpected git failure was caught and the served tree reset to
  the pre sha).
  ``pre_sha`` is the served commit before the pass; ``new_sha`` the served commit
  after (== ``pre_sha`` unless ``updated``); ``target_sha`` the resolved
  ``origin/main``.
  """

  status: str
  pre_sha: str | None
  new_sha: str | None
  target_sha: str | None
  conflict_paths: list[str] = field(default_factory=list)
  error: str | None = None
  # Exact reviewed release/upstream commit captured while RECONCILE_LOCK is
  # still held. Hook refresh reads every allowlisted blob from this immutable
  # generation rather than trusting a locally merged HEAD or a moving ref.
  hook_source_sha: str | None = None
  reconciliation: app_git.ReconciliationReceipt = field(
    default_factory=app_git.ReconciliationReceipt,
  )
  # The net local tree carried by an updated release, or the parked conflict
  # worktree and its unresolved paths.
  overlay: dict | None = None
  local_tests: dict | None = None

  @classmethod
  def unchanged(
    cls, status: str, pre: str | None, target: str | None = None, **fields,
  ) -> "ReconcileResult":
    """A pass that left the served tree at ``pre``."""
    return cls(status, pre, pre, target, **fields)


def platform_update_progress() -> PlatformUpdateProgress:
  """Return a snapshot of the current/recent owner-triggered update operation."""
  with _PROGRESS_LOCK:
    try:
      payload = json.loads(UPDATE_PROGRESS_PATH.read_text())
      if not isinstance(payload, dict):
        raise ValueError("progress is not an object")
      return PlatformUpdateProgress(
        plan_id=(
          payload.get("plan_id")
          if isinstance(payload.get("plan_id"), str)
          else None
        ),
        target_sha=(
          payload.get("target_sha")
          if isinstance(payload.get("target_sha"), str)
          else None
        ),
        image_digest=(
          payload.get("image_digest")
          if isinstance(payload.get("image_digest"), str)
          else None
        ),
        phase=(
          payload.get("phase")
          if payload.get("phase") in {phase.value for phase in PlatformUpdatePhase}
          else PlatformUpdatePhase.IDLE.value
        ),
        active=bool(payload.get("active", False)),
        error=(
          payload.get("error")
          if isinstance(payload.get("error"), str)
          else None
        ),
        updated_at=float(payload.get("updated_at", 0.0)),
        # Records written before these fields existed were all Applies.
        operation=(
          _OVERLAY_FINISH if payload.get("operation") == _OVERLAY_FINISH
          else "apply"
        ),
        result=(
          payload.get("result")
          if payload.get("result") in _OVERLAY_FINISH_RESULTS
          else None
        ),
      )
    except (OSError, ValueError, TypeError):
      return PlatformUpdateProgress(**_UPDATE_PROGRESS)


def _set_update_progress(
  phase: PlatformUpdatePhase,
  *,
  plan_id: str | None,
  target_sha: str | None,
  active: bool,
  error: str | None = None,
  image_digest: str | None = None,
  operation: Literal["apply", "overlay_finish"] = "apply",
  result: str | None = None,
) -> None:
  """Publish one phase transition from either the event loop or worker thread."""
  with _PROGRESS_LOCK:
    _log_progress_transition(phase, plan_id=plan_id, target_sha=target_sha, error=error)
    _UPDATE_PROGRESS.update(
      plan_id=plan_id,
      target_sha=target_sha,
      image_digest=image_digest,
      phase=phase.value,
      active=active,
      error=error,
      updated_at=time.time(),
      operation=operation,
      result=result,
    )
    _atomic_write_text(
      UPDATE_PROGRESS_PATH,
      json.dumps(_UPDATE_PROGRESS, sort_keys=True),
    )


def _log_progress_transition(
  phase: PlatformUpdatePhase,
  *,
  plan_id: str | None,
  target_sha: str | None,
  error: str | None,
) -> None:
  """Leave a traceable history of each update; the progress file keeps only the latest phase.

  Caller holds ``_PROGRESS_LOCK``, so the previous phase is the one this replaces.
  """
  previous = _UPDATE_PROGRESS.get("phase")
  started = float(_UPDATE_PROGRESS.get("updated_at") or 0.0)
  same_plan = _UPDATE_PROGRESS.get("plan_id") == plan_id and started
  took = f" after {time.time() - started:.1f}s in {previous}" if same_plan else ""
  level = logging.WARNING if error else logging.INFO
  log.log(
    level, "platform update %s -> %s: phase %s%s%s",
    (plan_id or "-")[:12], (target_sha or "-")[:12], phase.value, took,
    f"; error: {error}" if error else "",
  )


def current_update_progress() -> PlatformUpdateProgress:
  """Progress as readers should see it: a record a dead process left active is retired.

  Most boots never take the reconcile lock, so without this an Apply cut off
  by a restart would read as active until the next update, and a client
  following that update would wait for an outcome that can no longer arrive.
  """
  progress = platform_update_progress()
  if not progress["active"]:
    return progress
  try:
    with _reconcile_flock(blocking=False):
      pass
  except PlatformUpdateError:
    return progress  # A live reconcile holds the lock: the record is current.
  return platform_update_progress()


def _finish_interrupted_update_progress() -> None:
  """Retire an active record after its process died.

  The caller has acquired the cross-process reconcile lock, proving that no
  earlier reconciler still owns the transaction. The in-process Apply lock is
  the one exception: its worker has just acquired this lock and is still live.
  """
  if _APPLY_LOCK.locked():
    return
  _retire_dead_progress()


def _retire_dead_progress() -> str | None:
  """Mark an active record failed; the caller proved its owner is gone.

  Returns the retired record's id, whose leftover test runners were ended.
  """
  if not UPDATE_PROGRESS_PATH.exists():
    return None
  progress = platform_update_progress()
  if not progress["active"]:
    return None
  finish = progress.get("operation") == _OVERLAY_FINISH
  # Its local tests lead their own sessions and outlive it; end exactly them.
  _end_finish_test_processes(progress["plan_id"])
  _set_update_progress(
    PlatformUpdatePhase.FAILED,
    plan_id=progress["plan_id"],
    target_sha=progress["target_sha"],
    image_digest=progress["image_digest"],
    active=False,
    operation=progress.get("operation") or "apply",
    error=(
      # Nothing retries it. Its parked resolution stays parked until a finish
      # completes, so status says whether finishing it again is still owed.
      "Möbius stopped before finishing this resolved update, and nothing "
      "retried it; local tests it left running were ended. Check "
      "/api/platform/status: "
      "if the update still waits for its resolution, finish it again naming "
      "this operation as retry_operation_id."
      if finish else
      "Möbius restarted before this update finished. Review the update again "
      "before retrying."
    ),
  )
  return progress["plan_id"]


def _finish_test_marker(operation_id: str) -> str:
  """The run marker an overlay finish's local-test runners carry.

  Derived from the operation id alone, which every updater keeps on the
  record (an older image's retirement drops ``operation``), and in a
  namespace no Apply or agent run uses, so it names only that finish's runs.
  """
  from app.process_groups import run_marker
  return run_marker(f"mobius-platform-overlay-finish-tests:{operation_id}")


def _end_finish_test_processes(operation_id: str | None) -> int:
  """End test runners a finish that is proven gone left behind."""
  if not operation_id:
    return 0
  from app.process_groups import terminate_run_processes
  try:
    return terminate_run_processes(
      _finish_test_marker(operation_id), logger=log,
      label=f"platform overlay finish {operation_id[:12]}",
    )
  except Exception:
    log.warning("could not end a stopped finish's local tests", exc_info=True)
    return 0


def _update_plan_id(
  current_sha: str,
  target_sha: str,
  image_digest: str | None = None,
  *,
  evidence: str = "",
) -> str:
  """Deterministic identity for the exact local tip + reviewed release pair.

  ``evidence`` is ``_plan_evidence``: a disposition note or
  merged-contribution witness written after Review, or an official branch
  fetched or deepened after it, changes what Apply sets aside, and a changed
  release channel or followed release changes which release Apply may
  install, so each makes the reviewed plan stale.
  """
  if image_digest:
    material = f"mobius-platform-update-v2\0{current_sha}\0{target_sha}\0{image_digest}"
  else:
    material = f"mobius-platform-update-v1\0{current_sha}\0{target_sha}"
  if evidence:
    material += f"\0overlay-evidence\0{evidence}"
  return hashlib.sha256(material.encode()).hexdigest()


def _plan_evidence(repo: Path) -> str:
  """What a reviewed plan is bound to besides its two commits, and what the
  status summary is cached on.

  On Main that is ``app_git.overlay_evidence_fingerprint`` alone, so an
  instance that never chose a channel keeps the plan ids it had. Any other
  channel adds itself and the release it follows: a plan reviewed before the
  owner switched, or before a check moved, proved or withdrew the followed
  release, is stale. Fetch-free.
  """
  evidence = app_git.overlay_evidence_fingerprint(repo)
  channel = followed_channel()
  if channel == platform_channel.MAIN:
    return evidence
  followed = _followed_release(repo)
  material = "\0".join((
    evidence, "release-channel", str(channel), str(followed.sha), str(followed.waiting),
    str(followed.image_digest),
  ))
  return hashlib.sha256(material.encode()).hexdigest()


def _validate_update_plan(
  repo: Path,
  *,
  plan_id: str,
  current_sha: str,
  target_sha: str,
  image_digest: str | None = None,
) -> str:
  """Reject a stale or substituted preview before reconcile mutates the tree.

  Returns the evidence (``_plan_evidence``) the plan was validated against.
  A caller that fetches afterwards must find that evidence unchanged before
  it touches the checkout (``_deepen_before_reviewed_pass``).
  """
  if not re.fullmatch(r"[0-9a-f]{40,64}", current_sha or ""):
    raise PlatformUpdateError("update_plan_invalid")
  if not re.fullmatch(r"[0-9a-f]{40,64}", target_sha or ""):
    raise PlatformUpdateError("update_plan_invalid")
  if image_digest is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest):
    raise PlatformUpdateError("update_plan_invalid")
  # The plan for a Stable release names the image that release proved. A plan
  # without it, or with another, is refused whatever id it carries.
  proven = release_image_digest(target_sha, repo)
  if proven and image_digest != proven:
    raise PlatformUpdateError("update_plan_invalid")
  evidence = _plan_evidence(repo)
  if plan_id != _update_plan_id(
    current_sha, target_sha, image_digest, evidence=evidence,
  ):
    raise PlatformUpdateError("update_plan_invalid")

  wait_for_swappable_source(repo)
  local = _local_branch(repo)
  if _rev(repo, local) != current_sha:
    raise PlatformUpdateError("update_plan_stale")
  # The reviewed target must still resolve to that exact commit object. Passing
  # the full oid onward (rather than origin/main) pins Apply even if its fetch
  # observes a newer remote head.
  resolved = _rev(repo, target_sha)
  if resolved != target_sha:
    raise PlatformUpdateError("update_plan_target_missing")
  pending = unfinished_update(repo)
  if pending and (
    pending["target_sha"] != target_sha or pending["stage"] == "settling"
  ):
    raise PlatformUpdateError("finish_update_first")
  return evidence


def _scrubbed_git_env(repo: Path) -> dict:
  """``app_git``'s scrubbed, ceiling-pinned git env — the same isolation as
  its own ``_run``."""
  return app_git._git_env(repo)


def _git(
  *args: str,
  repo: Path = PLATFORM_REPO,
  check: bool = True,
  timeout: int = _GIT_TIMEOUT,
  stdin: str | None = None,
) -> subprocess.CompletedProcess:
  """Run ``git -C repo <args>`` in text mode under the scrubbed, ceiling-pinned
  env. ``check=False`` lets callers read a non-zero return (a merge-base miss, a
  merge conflict) instead of raising."""
  return subprocess.run(
    ["git", "-C", str(repo), *args],
    capture_output=True, text=True, timeout=timeout, check=check,
    env=_scrubbed_git_env(repo), input=stdin,
  )


# One status read resolves each ref once (``_status_ref_reads``). Its parts
# already read refs at different moments, so one value per read is no less
# consistent, and polling Settings no longer repeats the same Git processes.
_status_refs: contextvars.ContextVar[dict[tuple[str, str], str] | None] = (
  contextvars.ContextVar("platform_status_refs", default=None)
)


@contextlib.contextmanager
def _status_ref_reads():
  """Within this read-only scope ``_rev`` answers each ref at most once."""
  token = _status_refs.set({})
  try:
    yield
  finally:
    _status_refs.reset(token)


def _rev(repo: Path, ref: str) -> str:
  """The commit sha ``ref`` resolves to, or ``""`` if it does not resolve."""
  reads = _status_refs.get()
  key = (str(repo), ref)
  if reads is not None and key in reads:
    return reads[key]
  proc = _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}",
              repo=repo, check=False)
  value = proc.stdout.strip()
  if reads is not None:
    reads[key] = value
  return value


def _local_branch(repo: Path = PLATFORM_REPO) -> str:
  """The repo's actual working branch. A clone of ``origin/main`` checks out
  ``main``, but detect it rather than assume so a differently-defaulted clone
  (some git versions, a ``master`` default) still reconciles. A detached HEAD
  falls back to ``main``."""
  name = _git(
    "rev-parse", "--abbrev-ref", "HEAD", repo=repo, check=False,
  ).stdout.strip()
  return name if name and name != "HEAD" else LOCAL_BRANCH


def _head_detached(repo: Path = PLATFORM_REPO) -> bool:
  name = _git(
    "rev-parse", "--abbrev-ref", "HEAD", repo=repo, check=False,
  ).stdout.strip()
  return name == "HEAD"


# What the owner reads wherever an update refuses because of the served
# checkout: Settings' review and Apply, Finish, and the rebuild confirmation.
SOURCE_OFF_MAIN_MESSAGE = (
  "Möbius's own source is on a work branch instead of main, so this update "
  "can't install safely. Ask an agent in chat to switch it back to main "
  "(your work on that branch is kept), then review the update again."
)
# A detached served checkout needs no switch: the updater reattaches it to main
# and keeps its commits. Switching it by hand would leave them on no branch.
MAIN_HELD_ELSEWHERE_MESSAGE = (
  "Möbius's own source can't return to its main branch because another "
  "working copy has main open, so this update can't install safely. Ask an "
  "agent in chat to free main in that other copy without discarding its "
  "changes, then review the update again. Leave Möbius's own source as it "
  "is: the update moves it back to main and keeps its work."
)
SOURCE_LOCKED_MESSAGE = (
  "Git has Möbius's own source locked, so this update can't install yet. "
  "Nothing was changed. Try again in a minute. If you see this again, a Git "
  "command was probably cut off and left its lock behind: ask an agent in "
  "chat to check that no Git command is still using Möbius's source and move "
  "the leftover index.lock aside, then review the update again."
)
SOURCE_REFUSAL_MESSAGES = {
  "platform_source_off_main": SOURCE_OFF_MAIN_MESSAGE,
  "platform_main_held_elsewhere": MAIN_HELD_ELSEWHERE_MESSAGE,
  "platform_source_locked": SOURCE_LOCKED_MESSAGE,
}

# Every Git command that writes the index, ``git status`` included, holds its
# lock for a moment. One still there after this long belongs to a command that
# is stuck or was cut off.
_INDEX_LOCK_GRACE_SECONDS = 5.0
_INDEX_LOCK_POLL_SECONDS = 0.1


def require_swappable_source(repo: Path = PLATFORM_REPO) -> None:
  """Refuse now, without waiting, a swap that could not run on the live checkout.

  The swap needs ``LOCAL_BRANCH`` (``require_update_branch``) and Git's index
  lock, which it takes to carry working edits. For an image update it runs in
  the new container's boot, so a lock left by a Git command that was cut off
  fails every boot of that image until the host rolls the container back.
  Nothing here can prove such a lock dead, so it is reported, never removed.

  A Git command in progress refuses too: ``wait_for_swappable_source`` first
  gives it time to finish, wherever sleeping is allowed.
  """
  require_update_branch(repo)
  if _index_files(repo)[1].exists():
    raise PlatformUpdateError("platform_source_locked")


def wait_for_swappable_source(repo: Path = PLATFORM_REPO) -> None:
  """``require_swappable_source``, once a Git command in progress had time to
  finish. The branch is read after the wait, because that command may be the
  one switching it. Sleeps (``wait_for_git_to_finish``)."""
  wait_for_git_to_finish(repo)
  require_swappable_source(repo)


def wait_for_git_to_finish(repo: Path = PLATFORM_REPO) -> None:
  """Give a Git command holding the live index a few seconds to finish.

  Decides nothing: the caller checks the source afterwards. It sleeps, so it
  must not run on the event loop or in the chat writer. A branch switch frees
  the index just before it moves HEAD, so the lock has to be gone on two
  looks, one poll apart, before the branch can be trusted.
  """
  try:
    lock = _index_files(repo)[1]
  except subprocess.CalledProcessError:
    return  # Git can't read this checkout; the caller's check refuses it.
  if not lock.exists():
    return
  deadline = time.monotonic() + _INDEX_LOCK_GRACE_SECONDS
  free_looks = 0
  while free_looks < 2 and (free_looks or time.monotonic() < deadline):
    time.sleep(_INDEX_LOCK_POLL_SECONDS)
    free_looks = 0 if lock.exists() else free_looks + 1


def require_update_branch(repo: Path = PLATFORM_REPO) -> None:
  """Refuse to start an update while another branch is checked out.

  The served source has one writable branch, ``LOCAL_BRANCH``. The swap that
  installs a prepared update carries working edits through
  ``app_git.commit_local``, which refuses any other branch, and for an image
  update that swap runs only after the container was replaced: every boot of
  the new image then refuses until someone checks the branch out again. Refuse
  while nothing has changed instead. A detached HEAD at a commit is accepted
  because the updater reattaches it to ``LOCAL_BRANCH`` itself
  (``_reattach_detached_head``), unless another worktree has that branch
  checked out: Git then refuses the reattachment, and the refusal has its own
  code because the remedy is to free that branch, not to switch the served
  checkout (which would strand its detached commits). The attached branch is read
  with ``symbolic-ref``: an unborn (orphan) branch is attached too, although
  ``rev-parse --abbrev-ref`` prints ``HEAD`` for it as for a detached one.
  """
  proc = _git("symbolic-ref", "-q", "HEAD", repo=repo, check=False)
  if proc.returncode == 0:
    if proc.stdout.strip() == f"refs/heads/{LOCAL_BRANCH}":
      return
  elif proc.returncode == 1 and _rev(repo, "HEAD"):
    if not _branch_held_by_a_worktree(repo, LOCAL_BRANCH):
      return  # detached at a commit that can be reattached
    raise PlatformUpdateError("platform_main_held_elsewhere")
  raise PlatformUpdateError("platform_source_off_main")


def _branch_held_by_a_worktree(repo: Path, branch: str) -> bool:
  """Whether a worktree of ``repo`` has ``branch`` checked out, which makes Git
  refuse to check it out anywhere else. A worktree whose folder is gone holds
  it too until it is pruned. An unreadable list counts as held. The list is
  read as NUL-separated bytes: worktree paths are raw filesystem bytes, which
  need not decode as text."""
  proc = subprocess.run(
    ["git", "-C", str(repo), "worktree", "list", "--porcelain", "-z"],
    capture_output=True, check=False, timeout=_GIT_TIMEOUT,
    env=_scrubbed_git_env(repo),
  )
  return proc.returncode != 0 or (
    b"branch refs/heads/" + os.fsencode(branch) in proc.stdout.split(b"\0")
  )


def _reattach_detached_head(repo: Path, local: str) -> None:
  """Move the working branch to the current detached HEAD, preserving the
  worktree. This makes the subsequent ``commit_local`` land on the branch the
  reconcile will actually fast-forward/merge."""
  if _head_detached(repo):
    _git("checkout", "-B", local, "HEAD", repo=repo)


def _has_origin(repo: Path = PLATFORM_REPO) -> bool:
  return _git("remote", "get-url", "origin", repo=repo, check=False).returncode == 0


def _is_shallow(repo: Path = PLATFORM_REPO) -> bool:
  return _git(
    "rev-parse", "--is-shallow-repository", repo=repo, check=False,
  ).stdout.strip() == "true"


_OBJECT_ID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# Commit ids name their whole history, so the ancestry of two exact commits
# never changes, except that a shallow clone's missing history can later be
# fetched: that only adds ancestry, so "yes" is kept for good and "no" only
# while the clone's shallow boundary file is unchanged. Git errors (a missing
# object) are never kept. Keys are commit ids, so the set stays small: each
# status read asks about the same handful of releases.
_ANCESTRY_CACHE_LIMIT = 512
_ancestry_cache: dict[tuple, bool] = {}


def _shallow_boundary(repo: Path) -> tuple | None:
  """The clone's shallow boundary identity, or None when it cannot be read."""
  git_dir = repo / ".git"
  if not git_dir.is_dir():
    return None  # a linked worktree or gitfile: do not guess its common dir
  try:
    current = (git_dir / "shallow").stat()
  except FileNotFoundError:
    return ("complete",)
  except OSError:
    return None
  return (current.st_ino, current.st_mtime_ns, current.st_size)


def _is_ancestor(
  repo: Path, ancestor: str, descendant: str, *, timeout: int = _GIT_TIMEOUT,
) -> bool:
  """Whether ``ancestor`` is an ancestor of (or equal to) ``descendant``."""
  exact = bool(
    _OBJECT_ID_RE.fullmatch(ancestor) and _OBJECT_ID_RE.fullmatch(descendant)
  )
  if exact:
    if _ancestry_cache.get((str(repo), ancestor, descendant)):
      return True
    boundary = _shallow_boundary(repo)
    negative_key = (str(repo), ancestor, descendant, boundary)
    if boundary is not None and negative_key in _ancestry_cache:
      return False
  code = _git(
    "merge-base", "--is-ancestor", ancestor, descendant,
    repo=repo, check=False, timeout=timeout,
  ).returncode
  if exact and code in (0, 1):
    if len(_ancestry_cache) >= _ANCESTRY_CACHE_LIMIT:
      _ancestry_cache.clear()
    if code == 0:
      _ancestry_cache[(str(repo), ancestor, descendant)] = True
    elif boundary is not None:
      _ancestry_cache[negative_key] = False
  return code == 0


def release_contains(ancestor: str | None, descendant: str | None, repo: Path = PLATFORM_REPO) -> bool:
  """Whether the ``descendant`` release carries ``ancestor`` (equal counts).

  False when either is unknown or a commit is not in this clone, so a caller
  never treats an unproven release as installed.
  """
  if not ancestor or not descendant:
    return False
  return ancestor == descendant or _is_ancestor(repo, ancestor, descendant)


def _unmerged_paths(repo: Path = PLATFORM_REPO) -> list[str]:
  """Paths with unmerged index entries, read without writing the index.

  ``git diff`` may refresh and rewrite a stale index, and the candidate's
  index mtime is a stall progress signal (``update_progress_signals``), so a
  status read would reset the stall it reports.
  """
  out = _git("ls-files", "-u", "-z", repo=repo, check=False)
  paths: list[str] = []
  for entry in out.stdout.split("\0"):
    path = entry.split("\t", 1)[1] if "\t" in entry else ""
    if path and path not in paths:
      paths.append(path)
  return paths


def _rebase_in_progress(repo: Path = PLATFORM_REPO) -> bool:
  """Legacy sequencer state left by an updater or resolver from an older build."""
  git_dir = repo / ".git"
  return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()


def _merge_in_progress(repo: Path = PLATFORM_REPO) -> bool:
  return bool(_rev(repo, "MERGE_HEAD"))


def _reconcile_in_progress(repo: Path = PLATFORM_REPO) -> bool:
  return _rebase_in_progress(repo) or _merge_in_progress(repo)


def _abort_interrupted(repo: Path = PLATFORM_REPO) -> None:
  """Abort a current merge or a legacy rebase left half-finished by a crash."""
  if _rebase_in_progress(repo):
    _git("rebase", "--abort", repo=repo, check=False)
  if _merge_in_progress(repo):
    _git("merge", "--abort", repo=repo, check=False)


def _write_reconcile_pre(
  pre: str, tip: str | None = None, *, saved_refs: list[str] | None = None,
  revert: dict | None = None, capture: dict | None = None,
) -> None:
  """Own one checkout transition and its recovery receipt until settlement.

  ``capture`` marks a capture or give-back moving the branch between the
  served tip and ``pre`` (``_capture_journal``); boot settles it first."""
  journal = {"pre": pre, "tip": tip}
  if saved_refs:
    journal["saved_refs"] = saved_refs
  if revert is not None:
    journal["revert"] = revert
  if capture is not None:
    journal["capture"] = capture
  _atomic_write_text(
    RECONCILE_PRE_FLAG, json.dumps(journal, separators=(",", ":")) + "\n",
  )


def _clear_reconcile_pre() -> None:
  RECONCILE_PRE_FLAG.unlink(missing_ok=True)


def _read_reconcile_journal() -> dict:
  if not RECONCILE_PRE_FLAG.exists():
    return {}
  raw = RECONCILE_PRE_FLAG.read_text().strip()
  try:
    value = json.loads(raw)
  except json.JSONDecodeError:
    # Legacy PRE alone cannot prove ownership of any later branch tip.
    return {"pre": raw or None, "tip": None}
  return value if isinstance(value, dict) else {}


def _read_reconcile_pre() -> tuple[str | None, str | None]:
  journal = _read_reconcile_journal()
  return journal.get("pre") or None, journal.get("tip") or None


def boot_guard_clean_served_tree(repo: Path = PLATFORM_REPO) -> str:
  """Recover an interrupted checkout only after retaining its working state.

  Recovery runs before agent writers start. Git's reverse checkout still runs
  first, but a partial write can leave the worktree different from its index.
  Preserve both before the boot-only repair. This is not exclusion of arbitrary
  external filesystem writers, which must coordinate with the boot transaction.
  """
  if not (repo / ".git").exists():
    return "boot_guard[skipped] no_git"
  local = _local_branch(repo)
  journal = _read_reconcile_journal()
  if journal.get("revert"):
    # A forced image revert owns source AND receipt, even after the prepared
    # record was written. Do not reinterpret its old source as a fresh swap.
    revert = journal["revert"]
    _revert_swap(repo, revert["record"], reason=revert["reason"])
    return "boot_guard[reverted]"
  if journal.get("capture"):
    _settle_capture(repo, local, journal)
    journal = _read_reconcile_journal()
  _release_dead_capture(repo)
  pre, tip = _read_reconcile_pre()
  interrupted = _reconcile_in_progress(repo)
  current = _rev(repo, local)
  saved_work = saved_index = None
  if (pre and _rev(repo, pre) and current in {pre, tip}) or interrupted:
    saved_work, saved_index = _preserve_checkout_state(repo, current, pre or current)
    saved_refs = list(dict.fromkeys([
      *journal.get("saved_refs", []), *[ref for ref in (saved_work, saved_index) if ref],
    ]))
    _write_reconcile_pre(pre or current, tip if pre else current, saved_refs=saved_refs)
  else:
    saved_refs = journal.get("saved_refs", [])
  def receipt(summary: str) -> str:
    refs = ", ".join(saved_refs)
    if refs:
      _write_rolled_back_flag(tip or pre or current,
                             f"Interrupted checkout recovered. Saved work: {refs}.")
    return summary + (f" saved_work={saved_work}" if saved_work else "") + (
      f" saved_index={saved_index}" if saved_index else ""
    )

  _abort_interrupted(repo)
  if pre and _rev(repo, pre):
    current = _rev(repo, local)
    restored = False
    if current == tip:
      restored = _restore_candidate(repo, local, tip, pre)
      if not restored and _rev(repo, local) == pre:
        _reset_hard_to(repo, local, pre)
        restored = _forced_checkout_matches_target(repo, pre, tip)
    elif current == pre:
      _reset_hard_to(repo, local, pre)
      restored = _forced_checkout_matches_target(repo, pre, tip or pre)
    else:
      # A newer branch owner is not ours to reset. Clear the old marker only
      # when its checkout is coherent on every possibly changed path.
      restored = all(_checkout_matches_transition_target(repo, current, endpoint)
                     for endpoint in (pre, tip) if endpoint)
      if restored:
        summary = receipt(f"boot_guard[preserved] pre={_short(pre)}")
        _clear_reconcile_pre()
        _restore_working_edits(repo, local)
        return summary
    if not restored:
      raise BootTransactionError("Interrupted checkout needs source recovery; marker retained")
    summary = receipt(f"boot_guard[reset] pre={_short(pre)}")
    _clear_reconcile_pre()
    _restore_working_edits(repo, local)
    return summary
  if interrupted:
    _reset_hard_to(repo, local, current)
    if not _forced_checkout_matches_target(repo, current, current):
      raise BootTransactionError("Interrupted merge needs source recovery")
  summary = receipt("boot_guard[clean]")
  _clear_reconcile_pre()
  _restore_working_edits(repo, local)
  return summary


def _fetch(repo: Path = PLATFORM_REPO, *refspecs: str) -> bool:
  """Bounded ``git fetch`` from origin; False (offline, unreachable, or hung) is
  non-fatal — the caller keeps serving the current clone. Explicit refspecs
  refresh exactly those refs even on a clone with stale local fetch settings.
  The refs move together or not at all: a failed update of one (a locked ref)
  must not leave ``origin/main`` and the Stable refs from different moments,
  for status and review to read as one official history."""
  try:
    proc = _git(
      "fetch", "--atomic", "--no-tags", "origin", *refspecs,
      repo=repo, check=False, timeout=_FETCH_TIMEOUT,
    )
    return proc.returncode == 0
  except (subprocess.TimeoutExpired, OSError):
    return False


def _fetch_unshallow(repo: Path = PLATFORM_REPO) -> None:
  """Deepen a shallow clone so a merge can find a real merge base. Best-effort:
  an offline/timeout failure leaves the clone shallow and the caller's merge
  either still succeeds (the base was inside the shallow window) or reports a
  conflict, which fails closed to serve-old — never a hard reset."""
  try:
    _git(
      "fetch", "--unshallow", "--no-tags", "origin",
      repo=repo, check=False, timeout=_FETCH_TIMEOUT,
    )
  except (subprocess.TimeoutExpired, OSError):
    pass


def _kept_marker(copy: Path) -> Path:
  return copy.with_name(f"{copy.name}.kept")


def _overlay_candidate_path(repo: Path) -> Path:
  """The resolver copy's folder: the first name not holding a copy that a
  cancelled restore left behind (``_drop_parked_resolution``)."""
  first = path = repo / ".git" / _OVERLAY_CANDIDATE_DIRNAME
  number = 1
  while path.exists() and _kept_marker(path).exists():
    number += 1
    path = first.with_name(f"{first.name}-{number}")
  return path


def _parked_overlay_for(repo: Path, tip: str) -> dict | None:
  """The parked resolution that still belongs to the served tip, if any.

  A merge is parked against the committed tip the owner had (``served``);
  its candidate worktree must still exist for a resolver to finish it. Later
  commits on top of that tip do not orphan it: continuing the resolution
  merges them with the resolver's answer.
  """
  parked = (_read_conflict_flag() or {}).get("overlay")
  if not parked or not tip:
    return None
  worktree = Path(str(parked.get("worktree") or _overlay_candidate_path(repo)))
  served = str(parked.get("served") or "")
  if not served or not (worktree / ".git").exists():
    return None
  if served != tip and not _is_ancestor(repo, served, tip):
    return None
  return parked


def _commit_tree_oid(repo: Path, commit: str) -> str | None:
  """Resolve one commit's tree without accepting another object type."""
  if not commit:
    return None
  oid = _git(
    "rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}",
    repo=repo, check=False,
  ).stdout.strip().lower()
  return oid if re.fullmatch(r"[0-9a-f]{40}", oid) else None


def _target_working_tree_oid(repo: Path, target: str) -> str:
  """Snapshot target-tracked bytes, without admitting independent owner files.

  Capture includes untracked work for preservation; checkout proof must not.
  In particular, Git retains a removed gitlink's directory on disk.
  """
  with tempfile.TemporaryDirectory(prefix="mobius-checkout-proof-") as tmp:
    index = Path(tmp) / "index"
    app_git._run_with_index(repo, index, "-c", "core.sparseCheckout=false", "read-tree", target)
    app_git._run_with_index(repo, index, "-c", "core.sparseCheckout=false", "add", "-u", ".")
    return app_git._run_with_index(repo, index, "write-tree").stdout.strip()


def _checkout_matches_transition_target(repo: Path, target: str, other: str) -> bool:
  """Prove index and worktree agree with target on the transition's paths.

  Independent dirty paths are allowed. A successful two-tree reverse alone
  is not this proof: with an old index it may keep partially written files.
  """
  def changed_paths(left: str, right: str) -> set[str]:
    return set(_git("diff-tree", "--no-commit-id", "--name-only", "-r", "-z",
                    left, right, repo=repo).stdout.split("\0")) - {""}
  paths = changed_paths(target, other)
  if not paths:
    return True
  index = _git("write-tree", repo=repo, check=False)
  if index.returncode:
    return False  # An unmerged index cannot prove a coherent checkout.
  working = _target_working_tree_oid(repo, target)
  if paths & (changed_paths(target, index.stdout.strip()) | changed_paths(target, working)):
    return False
  present = set(_git("ls-tree", "-r", "--name-only", "-z", target, repo=repo).stdout.split("\0"))
  # Git diff ignores ignored additions. A retired source file must be absent,
  # but its path may now be a real directory (a file/directory replacement or
  # independent owner files). A symlink is still a leftover source entry.
  return all(path in present or not os.path.lexists(repo / path) or (
    (repo / path).is_dir() and not (repo / path).is_symlink()
  ) for path in paths)


def _forced_checkout_matches_target(repo: Path, target: str, displaced: str) -> bool:
  """Prove every tracked target byte and the whole index after forced repair.

  A fresh index trusts no flags/stat cache from the displaced checkout.
  Independent untracked files are not candidate source; only removed tracked
  paths must be absent (directories may now hold independent owner files).
  """
  index_tree = _git("write-tree", repo=repo, check=False)
  target_tree = _commit_tree_oid(repo, target)
  if (_rev(repo, "HEAD") != target or index_tree.returncode
      or index_tree.stdout.strip() != target_tree):
    return False
  with tempfile.TemporaryDirectory(prefix="mobius-forced-proof-") as tmp:
    index = Path(tmp) / "index"
    app_git._run_with_index(repo, index, "-c", "core.sparseCheckout=false", "read-tree", target)
    refreshed = app_git._run_with_index(
      repo, index, "-c", "core.sparseCheckout=false", "add", "-u", ".", check=False,
    )
    if (refreshed.returncode
        or app_git._run_with_index(repo, index, "write-tree").stdout.strip() != target_tree):
      return False
  target_paths = set(_git("ls-tree", "-r", "--name-only", "-z", target, repo=repo).stdout.split("\0"))
  displaced_paths = set(_git("ls-tree", "-r", "--name-only", "-z", displaced, repo=repo).stdout.split("\0"))
  return all(not os.path.lexists(repo / path) or (
    (repo / path).is_dir() and not (repo / path).is_symlink()
  ) for path in displaced_paths - target_paths)


def _index_needs_preservation(repo: Path, head: str) -> bool:
  """Tree equality misses cached-only versions, intent-to-add and flags."""
  staged = _git("ls-files", "--stage", "-z", repo=repo).stdout
  committed = _git("ls-tree", "-r", "-z",
                   "--format=%(objectmode) %(objectname) 0%x09%(path)",
                   head, repo=repo).stdout
  flags = _git("ls-files", "-v", "-z", repo=repo).stdout.split("\0")
  return staged != committed or any(entry and entry[0] != "H" for entry in flags)


def _ignored_checkout_obstructions(repo: Path, target: str) -> list[str]:
  """Ignored owner files a checkout of target could overwrite or remove.

  Native read-tree deliberately permits ignored collisions. Include both
  directions of file/directory replacement, without passing the target's
  entire tracked path list through command-line arguments.
  """
  target_paths = set(_git("ls-tree", "-r", "--name-only", "-z",
                          target, repo=repo).stdout.split("\0")) - {""}
  target_parents = {str(parent) for path in target_paths for parent in Path(path).parents}
  ignored = []
  for path in _git("ls-files", "--others", "--ignored", "--exclude-standard",
                   "-z", repo=repo).stdout.split("\0"):
    if path and (path in target_paths or path in target_parents
                 or any(str(parent) in target_paths for parent in Path(path).parents)):
      ignored.append(path)
  return ignored


def _checkout_transition(repo: Path, before: str, target: str, *, dry_run: bool = False) -> None:
  """Refuse destructive local collisions at every native checkout boundary.

  Git owns index locking and ordinary staged/worktree conflict detection; this
  adds the ignored-file preservation it deliberately omits. A dry run is not
  permission for the later checkout: both inspect the then-current files.
  """
  if _ignored_checkout_obstructions(repo, target):
    raise PlatformUpdateError("checkout_blocked_by_ignored_work")
  app_git.merge_trees_into_worktree(
    repo, before, target, dry_run=dry_run, timeout=_GIT_TIMEOUT,
  )


def _preserve_checkout_state(
  repo: Path, current: str, restoring: str, *, force_paths: list[str] | None = None,
) -> tuple[str | None, str]:
  """Keep worktree bytes and every staged blob in existing recovery refs.

  Conflict stages cannot be written as one ordinary Git tree. A recovery
  tree names their original stages and retains the raw index for exact repair;
  a split index's companion is part of that same saved index, not optional.
  Naming each blob also keeps it reachable through Git garbage collection.
  Callers removing a whole worktree include every ignored path they displace.
  A nested checkout with no commit cannot be snapshotted, so this raises
  rather than leave it out.
  """
  ignored = sorted(set(_ignored_checkout_obstructions(repo, restoring)) | set(force_paths or []))
  working = _working_tree_oid(repo, current, force_paths=ignored)
  work_ref = None
  if working != _commit_tree_oid(repo, current):
    snapshot = app_git._run(repo, "commit-tree", working, "-p", current,
                            "-m", "platform: work preserved from an interrupted checkout").stdout.strip()
    work_ref = _keep_set_aside(repo, snapshot)
  # Cached-tree equality misses intent-to-add and index flags. Keep the raw
  # index on every repair, even when its staged contents match the commit.
  staged = _git("ls-files", "--stage", "-z", repo=repo).stdout.split("\0")
  entries = []
  for entry in staged:
    if not entry:
      continue
    meta, path = entry.split("\t", 1)
    mode, oid, stage = meta.split()
    entries.append(f"{mode} {oid}\tstage-{stage}/{path}\0")
  raw_index = _git("rev-parse", "--git-path", "index", repo=repo).stdout.strip()
  index_blob = _git("hash-object", "-w", raw_index, repo=repo).stdout.strip()
  entries.append(f"100644 {index_blob}\toriginal-index\0")
  shared_index = _git("rev-parse", "--shared-index-path", repo=repo).stdout.strip()
  if shared_index:
    shared_blob = _git("hash-object", "-w", shared_index, repo=repo).stdout.strip()
    entries.append(f"100644 {shared_blob}\t{Path(shared_index).name}\0")
  with tempfile.TemporaryDirectory(prefix="mobius-recovery-index-") as tmp:
    index = Path(tmp) / "index"
    app_git._run_with_index(repo, index, "read-tree", "--empty")
    app_git._run_with_index(repo, index, "update-index", "-z", "--index-info", input="".join(entries))
    tree = app_git._run_with_index(repo, index, "write-tree").stdout.strip()
  snapshot = app_git._run(repo, "commit-tree", tree, "-p", current,
                          "-m", "platform: index preserved from an interrupted checkout").stdout.strip()
  index_ref = _keep_set_aside(repo, snapshot)
  return work_ref, index_ref


def _activate_candidate(repo: Path, local: str, pre_sha: str, tip: str) -> None:
  """Move the served branch to a complete candidate, compare-and-swap.

  The update refuses if another writer moved the local branch after
  ``pre_sha``; only after that succeeds does the checked-out tree follow.
  A two-tree checkout preserves independent index/worktree edits and refuses
  an overlapping edit or untracked collision instead of discarding it.
  """
  # Expected local conflicts need no ref mutation or crash marker. The real
  # checkout repeats these native checks, so a write after this preflight is
  # still refused rather than treated as permission to overwrite.
  try:
    _checkout_transition(repo, pre_sha, tip, dry_run=True)
  except Exception:
    # The earlier capture marker owns no checkout yet. A dry-run refusal
    # cannot have changed files; leaving it would make boot discard staging.
    captured_pre, captured_tip = _read_reconcile_pre()
    if captured_pre == pre_sha and captured_tip is None:
      _clear_reconcile_pre()
    raise
  _write_reconcile_pre(pre_sha, tip)
  try:
    _git("update-ref", f"refs/heads/{local}", tip, pre_sha, repo=repo)
  except Exception:
    _clear_reconcile_pre()  # nothing moved; the newer writer keeps its tree
    raise
  try:
    _checkout_transition(repo, pre_sha, tip)
    if not _checkout_matches_transition_target(repo, tip, pre_sha):
      raise PlatformUpdateError("candidate_checkout_incoherent")
  except Exception:
    # Keep the marker unless PRE's bytes are provably back: boot recovery
    # resets to PRE, and PRE may hold carried working edits.
    if _restore_candidate(repo, local, tip, pre_sha):
      _clear_reconcile_pre()
    raise


def _restore_working_edits(repo: Path, local: str) -> bool:
  """Return a transient working-tree overlay commit to uncommitted edits.

  Uncommitted edits are carried through a reconcile as a commit tagged with
  the ``working-tree`` unit so the candidate can move them; once the served tree
  has settled (updated, rolled back, or conflicted) that commit is unwound
  without changing working files or discarding staging made after capture.
  """
  head = _rev(repo, "HEAD")
  # An unsettled activation still needs its carried commit: the boot guard
  # restores PRE's bytes first, then unwinds it.
  if not head or _reconcile_in_progress(repo) or RECONCILE_PRE_FLAG.exists():
    return False
  trailers = _git(
    "show", "-s",
    f"--format=%(trailers:key={app_git.OVERLAY_UNIT_TRAILER},valueonly=true)"
    f"%x00%(trailers:key={app_git.OVERLAY_DISPOSITION_TRAILER},valueonly=true)",
    head, repo=repo, check=False,
  ).stdout
  unit, _, disposition = trailers.partition("\x00")
  if (
    unit.strip() != app_git.OVERLAY_WORKING_UNIT
    or disposition.strip() != "wip"
    or not _rev(repo, "HEAD~1")
  ):
    return False
  parent = _rev(repo, "HEAD~1")
  if _rev(repo, local) != head or _head_detached(repo):
    return False
  # A mixed reset replaces the entire index, including later staged-only
  # versions and flags. An index-only two-tree merge unwinds just the captured
  # WIP delta, preserving independent staging and refusing actual overlap.
  unwound = _git("read-tree", "-m", "-i", head, parent, repo=repo, check=False)
  if unwound.returncode:
    log.warning("platform: working overlay retained; newer staging overlaps its unwind")
    return False
  return _git("update-ref", f"refs/heads/{local}", parent, head,
              repo=repo, check=False).returncode == 0


def _reset_hard_to(repo: Path, local: str, sha: str) -> None:
  """Boot-only reset-hard equivalent, with a compare-and-swap branch move.

  Callers must first preserve displaced state under the checkout journal.
  Separating ref mutation from forced read-tree avoids reset --hard's
  unconditional ref write over a branch that moved after preservation.
  It stops before any of that when it would remove a nested checkout
  (``_nested_checkouts_in_the_way``).
  """
  expected = _rev(repo, local)
  pre, tip = _read_reconcile_pre()
  if expected not in {pre, tip}:
    raise BootTransactionError("Forced checkout branch changed; recovery marker retained")
  if _nested_checkouts_in_the_way(repo, sha):
    raise BootTransactionError("A nested checkout is in the forced checkout's way; recovery marker retained")
  _git("update-ref", f"refs/heads/{local}", sha, expected, repo=repo)
  # These flags can make reset --hard retain unchanged tracked working
  # bytes. Clear them only here, after callers durably save the raw index.
  # Command-local sparse overrides establish all tracked source, without
  # changing the owner's repository configuration.
  index = Path(_git("rev-parse", "--git-path", "index", repo=repo).stdout.strip())
  if not index.is_absolute():
    index = repo / index
  # Flag operations address stage zero, not unmerged entries. Those stages
  # remain untouched until forced read-tree replaces the preserved index.
  paths = []
  for entry in _git("ls-files", "--stage", "-z", repo=repo).stdout.split("\0"):
    if entry:
      metadata, path = entry.split("\t", 1)
      if metadata.endswith(" 0"):
        paths.append(path)
  path_input = "\0".join(paths) + ("\0" if paths else "")
  for flag in ("--no-skip-worktree", "--no-assume-unchanged"):
    app_git._run_with_index(
      repo, index, "-c", "core.sparseCheckout=false", "update-index", flag,
      "-z", "--stdin", input=path_input,
    )
  _git("symbolic-ref", "HEAD", f"refs/heads/{local}", repo=repo)
  _git("-c", "core.sparseCheckout=false", "read-tree", "--reset", "-u", sha, repo=repo)
  # read-tree can retain same-blob working bytes after clearing sparse flags.
  # Forced repair owns every tracked target entry, not just changed entries.
  _git("-c", "core.sparseCheckout=false", "checkout-index", "--all", "--force",
       "--ignore-skip-worktree-bits", repo=repo)


def _restore_candidate(repo: Path, local: str, tip: str, pre: str) -> bool:
  """Roll back only the exact candidate this update published.

  A failed compare-and-swap means another writer owns the branch now. Never
  reset that writer's commit or working tree. The reverse checkout likewise
  refuses to replace newer uncommitted work; the marker then owns recovery.
  """
  moved = _git(
    "update-ref", f"refs/heads/{local}", pre, tip,
    repo=repo, check=False,
  )
  if moved.returncode != 0:
    return False
  if _rev(repo, local) != pre:
    return False
  try:
    _checkout_transition(repo, tip, pre)
  except Exception:
    return False
  return _checkout_matches_transition_target(repo, pre, tip)


def _set_upstream(repo: Path, target: str) -> None:
  """Point the ``upstream`` marker branch at ``target`` (the last reconciled
  origin commit). ``branch -f`` creates it if absent (it never is on a real
  clone). ``upstream`` is never checked out, so force-moving it is safe."""
  _git("branch", "-f", UPSTREAM_BRANCH, target, repo=repo, check=False)


def _clear_upstream(repo: Path) -> None:
  """Remove the marker when a failed Apply started without one."""
  _git(
    "update-ref", "-d", f"refs/heads/{UPSTREAM_BRANCH}",
    repo=repo, check=False,
  )


def _import_probe(repo: Path = PLATFORM_REPO) -> tuple[bool, str]:
  """Run ``run_candidate_startup_check`` on ``repo``'s backend.

  The fresh interpreter validates the new on-disk tree, not this updater's
  already-imported modules. Returns ``(ok, error)``.
  """
  failure = run_candidate_startup_check(repo / "backend")
  if failure is None:
    return True, ""
  return False, failure[-_ERROR_EXCERPT_CHARS:]


@contextlib.contextmanager
def _reconcile_flock(*, blocking: bool = True):
  """Hold the cross-process reconcile lock (see :data:`RECONCILE_LOCK`). Released
  on context exit AND on process death (the fd closes), so a killed boot
  reconcile never leaves the lock held."""
  RECONCILE_LOCK.parent.mkdir(parents=True, exist_ok=True)
  fd = os.open(str(RECONCILE_LOCK), os.O_CREAT | os.O_RDWR, 0o644)
  try:
    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    try:
      fcntl.flock(fd, flags)
    except BlockingIOError as exc:
      raise PlatformUpdateError("platform_update_in_progress") from exc
    _finish_interrupted_update_progress()
    yield
  finally:
    try:
      fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
      os.close(fd)


def _atomic_write_text(path: Path, content: str) -> None:
  """Atomically publish one internal marker with owner-only permissions."""
  path.parent.mkdir(parents=True, exist_ok=True)
  fd, temporary = tempfile.mkstemp(
    dir=path.parent,
    prefix=f".{path.name}.",
    suffix=".tmp",
  )
  try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
      handle.write(content)
      handle.flush()
      os.fsync(handle.fileno())
    os.replace(temporary, path)
  except BaseException:
    try:
      os.unlink(temporary)
    except OSError:
      pass
    raise


def _write_conflict_flag(
  target: str | None,
  paths: list[str],
  chat_id: str | None = None,
  overlay: dict | None = None,
) -> None:
  """Persist a conflict so Settings keeps surfacing it across reloads.

  Line 0 is the target (``origin/main``) sha; optional ``chat:<id>`` and
  ``overlay:<json>`` lines record the resolver chat and the parked merge
  worktree; the remaining lines are conflicting paths.
  """
  body = [target or ""]
  if chat_id:
    body.append(f"chat:{chat_id}")
  if overlay:
    body.append("overlay:" + json.dumps(overlay, separators=(",", ":")))
  body.extend(paths)
  _atomic_write_text(CONFLICT_FLAG, "\n".join(body))


def _parked_at(target: str) -> str:
  """When this target's update first parked: kept across re-parks and
  rewrites of the same update, so it names one stall episode. Progress is
  measured from the flag, candidate and chat instead (``detect_update_stall``)."""
  previous = _read_conflict_flag() or {}
  kept = (previous.get("overlay") or {}).get("parked_at")
  if kept and previous.get("upstream") == target:
    return str(kept)
  return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_conflict_flag() -> dict | None:
  """Parse the conflict target, chat, parked tree merge and paths, or None.

  ``upstream`` is the target sha (named for backward compatibility with the
  status field, not the ``upstream`` branch)."""
  if not CONFLICT_FLAG.exists():
    return None
  lines = CONFLICT_FLAG.read_text().splitlines()
  target = lines[0].strip() if lines else ""
  chat_id: str | None = None
  overlay: dict | None = None
  paths: list[str] = []
  for line in lines[1:]:
    stripped = line.strip()
    if not stripped:
      continue
    if stripped.startswith("chat:"):
      chat_id = stripped[len("chat:"):] or None
    elif stripped.startswith("base:"):
      continue  # written by older updaters; never a path
    elif stripped.startswith("overlay:"):
      try:
        parsed = json.loads(stripped[len("overlay:"):])
      except ValueError:
        parsed = None
      overlay = parsed if isinstance(parsed, dict) else None
    else:
      paths.append(stripped)
  return {
    "upstream": target or None,
    "chat_id": chat_id,
    "overlay": overlay,
    "paths": paths,
  }


def _write_offline_flag(error: str) -> None:
  _atomic_write_text(OFFLINE_FLAG, error or "offline")


def _write_rolled_back_flag(target: str | None, error: str | None) -> None:
  """Persist a rollback so Settings can show "needs repair". Line 0 is the target
  sha; the rest is the import error (truncated) for the log/UI."""
  body = (target or "") + "\n" + (error or "")
  _atomic_write_text(ROLLED_BACK_FLAG, body)


def _read_rolled_back_flag() -> dict | None:
  if not ROLLED_BACK_FLAG.exists():
    return None
  text = ROLLED_BACK_FLAG.read_text()
  target, _, error = text.partition("\n")
  return {"target": target.strip() or None, "error": error.strip() or None}


def current_build_sha() -> str | None:
  """The current image's build SHA: the ``BUILD_SHA`` baked into the image,
  falling back to the env var."""
  try:
    from app.config import settings
    cand = (getattr(settings, "build_sha", "") or "").strip()
    if cand and cand != "unknown":
      return cand
  except Exception:
    pass
  env = (os.environ.get("BUILD_SHA") or "").strip()
  if env and env != "unknown":
    return env
  return None


def recorded_upstream_sha(repo: Path = PLATFORM_REPO) -> str | None:
  """The commit the clone was last reconciled to — the ``upstream`` branch tip.
  Set to HEAD at clone time and advanced to ``origin/main`` on each successful
  reconcile."""
  return _rev(repo, UPSTREAM_BRANCH) or None


def _latest_main_release(repo: Path) -> str | None:
  """The newest release of main this clone knows: ``origin/main`` unless it lags.

  A reviewed Apply can install an exact target fetched outside the tracking
  ref, leaving ``origin/main`` behind the installed ``upstream`` marker until
  the next check. Treating that older ref as the release would make Finish
  target an image older than the served source and misreport upstream's own
  changes as local ones.
  """
  remote = _rev(repo, DEFAULT_TARGET_REF) or None
  installed = recorded_upstream_sha(repo)
  if remote and installed and _is_ancestor(repo, remote, installed):
    return installed
  # A missing tracking ref stays unavailable, never "up to date".
  return remote


def followed_channel() -> str | None:
  """The channel whose releases this instance follows; None when the saved
  choice cannot be read.

  A hosted instance takes its release from the account service, which serves
  main, whatever a record it carries says.
  """
  if platform_activation.deployment_kind() == "railway":
    return platform_channel.MAIN
  return platform_channel.read_channel()


class FollowedRelease(NamedTuple):
  """The release this instance follows, as of the last check."""

  # The commit the checkout is compared with. None: this clone knows none.
  sha: str | None
  # Why no release is offered: the choice cannot be read
  # (``channel_record_unreadable``) or, on Stable, ``_stable_wait_reason``.
  # ``sha`` is then the installed release, so nothing is available and
  # nothing fails.
  waiting: str | None = None
  # On Stable, the digest of the image the release proved; Review, the plan and
  # the replacement request carry it, so the install is that image and not
  # whatever its commit tag names later. None on Main and while waiting.
  image_digest: str | None = None


def _followed_release(repo: Path) -> FollowedRelease:
  """The one answer to "which release does this instance follow". Fetch-free.

  Main follows the newest release of main. Stable follows the newest finished
  release the last check proved, and only forward: while that release is
  missing, not on stable or does not carry what is installed, the instance
  waits on the release it has. It never moves to an older or unrelated one.
  An unreadable choice waits too, on either channel's releases.
  """
  main = _latest_main_release(repo)
  channel = followed_channel()
  if channel == platform_channel.MAIN:
    return FollowedRelease(main)
  installed = _official_source_within(repo, main)
  if channel is None:
    return FollowedRelease(installed, "channel_record_unreadable")
  release = _rev(repo, _STABLE_RELEASE_REF) or None
  digest = _stable_release_image_digest(repo)
  waiting = _stable_wait_reason(repo, release, installed, digest)
  if waiting:
    return FollowedRelease(installed, waiting)
  return FollowedRelease(release, None, digest)


class ReleaseBaseline(NamedTuple):
  """What this instance follows and the official code it runs, for Settings."""

  channel: str | None
  # ``FollowedRelease.waiting``: why the channel offers nothing now.
  waiting: str | None
  # The release the channel follows; None when this clone knows none.
  followed_sha: str | None
  # The newest official commit the checkout contains, and its commit time.
  # Local changes are measured from it, so an update that is only available
  # never counts as one.
  installed_sha: str | None
  installed_committed_at: str | None
  # The newest finished Stable release the last check proved, and its name.
  stable_sha: str | None
  stable_version: str | None


def release_baseline(repo: Path = PLATFORM_REPO) -> ReleaseBaseline:
  """The followed release and the installed official commit. Fetch-free."""
  with _status_ref_reads():
    followed = _followed_release(repo)
    installed = _official_source_within(repo, followed.sha)
    return ReleaseBaseline(
      channel=followed_channel(),
      waiting=followed.waiting,
      followed_sha=followed.sha,
      installed_sha=installed,
      installed_committed_at=_commit_timestamp(repo, installed),
      stable_sha=_rev(repo, _STABLE_RELEASE_REF) or None,
      stable_version=_stable_release_version(repo),
    )


def release_image_digest(target_sha: str, repo: Path = PLATFORM_REPO) -> str | None:
  """The proven image digest the followed Stable release carries, when
  ``target_sha`` is that release; None on Main and for any other target.

  The one answer Review, Apply and the replacement request share, so a plan
  that names the followed release must name its image too.
  """
  if followed_channel() != platform_channel.STABLE:
    return None
  followed = _followed_release(repo)
  return followed.image_digest if followed.sha == target_sha else None


def _stable_wait_reason(
  repo: Path, release: str | None, installed: str | None, image_digest: str | None,
) -> str | None:
  """Why the newest finished Stable release is not offered; None when it is.

  A shallow clone can only add a wait here, never an offer: each test passes
  on a path Git found, and missing history only hides paths.
  """
  if not release:
    return "no_finished_release"
  # A release is installed as the image it proved; one whose image is not
  # recorded has nothing safe to install.
  if not image_digest:
    return "release_image_unknown"
  if not _on_first_parent_chain(repo, release, _rev(repo, _STABLE_BRANCH_REF)):
    return "release_not_on_stable"
  # A release that lacks installed official code would pair this source with
  # an older image: wait for the release that carries it.
  if not (installed and _is_ancestor(repo, installed, release)):
    return "installed_not_in_release"
  return None


# Commit ids name their whole history, so a "yes" never changes. A "no" can,
# once a shallow clone is deepened, and is asked again.
_first_parent_members: set[tuple[str, str, str]] = set()


def _on_first_parent_chain(repo: Path, commit: str, tip: str) -> bool:
  """Whether ``commit`` was merged into the branch now at ``tip`` as its own
  commit. A commit a merge only brought along (the main commit a Stable
  release ships) is in the branch's history but was never the branch itself.
  ``scripts/stable-release.py`` (``require_on_stable``) releases by this rule."""
  if not tip:
    return False
  key = (str(repo), commit, tip)
  if key in _first_parent_members:
    return True
  chain = _git(
    "rev-list", "--first-parent", tip, repo=repo, check=False,
  ).stdout.split()
  if commit not in chain:
    return False
  if len(_first_parent_members) >= _ANCESTRY_CACHE_LIMIT:
    _first_parent_members.clear()
  _first_parent_members.add(key)
  return True


def _stable_release_version(repo: Path) -> str | None:
  """The version name of the release ``_STABLE_RELEASE_REF`` points at."""
  release = _rev(repo, _STABLE_RELEASE_REF)
  if not release:
    return None
  names = _git(
    "for-each-ref", "--points-at", release, "--format=%(refname)",
    _STABLE_VERSION_PREFIX, repo=repo, check=False,
  ).stdout.split()
  return names[0].removeprefix(_STABLE_VERSION_PREFIX) if len(names) == 1 else None


def _stable_release_image_digest(repo: Path) -> str | None:
  """The image digest recorded for the release ``_STABLE_RELEASE_REF`` points at."""
  release = _rev(repo, _STABLE_RELEASE_REF)
  if not release:
    return None
  names = _git(
    "for-each-ref", "--points-at", release, "--format=%(refname)",
    _STABLE_IMAGE_PREFIX, repo=repo, check=False,
  ).stdout.split()
  if len(names) != 1:
    return None
  return "sha256:" + names[0].removeprefix(_STABLE_IMAGE_PREFIX)


def _newest_stable_release(repo: Path) -> platform_channel.FinishedRelease | None:
  """The newest finished Stable release origin can deliver, or None. Moves no ref.

  A tag exists before its release is finished, so the published release file
  names the release (``platform_channel.latest_finished_release``) and origin
  proves it: it must have a ``stable`` branch and tag that version on the
  commit the file records. An origin that lacks either (a mirror that has not
  caught up, a fork without releases) or tags another commit has no release
  to follow yet. That is an answer, unlike a lookup or origin that cannot be
  reached, which fails the check as an unreachable ``main`` does.
  """
  try:
    release = platform_channel.latest_finished_release()
  except platform_channel.ReleaseLookupError as exc:
    raise PlatformUpdateError("platform_fetch_failed") from exc
  if release is None:
    return None
  tag = f"refs/tags/{release.version}"
  try:
    # The second pattern lists an annotated tag's commit.
    listing = _git(
      "ls-remote", "origin", _STABLE_BRANCH_HEAD, tag, f"{tag}^{{}}",
      repo=repo, check=False, timeout=_FETCH_TIMEOUT,
    )
  except (subprocess.TimeoutExpired, OSError) as exc:
    raise PlatformUpdateError("platform_fetch_failed") from exc
  if listing.returncode != 0:
    raise PlatformUpdateError("platform_fetch_failed")
  refs: dict[str, str] = {}
  for line in listing.stdout.splitlines():
    commit, _, ref = line.partition("\t")
    refs[ref] = commit
  tagged = refs.get(f"{tag}^{{}}") or refs.get(tag)
  if _STABLE_BRANCH_HEAD in refs and tagged == release.commit:
    return release
  log.warning(
    "platform: origin cannot deliver release %s (stable branch: %s, tag names %s, "
    "release file records %s)",
    release.version, "present" if _STABLE_BRANCH_HEAD in refs else "missing",
    tagged or "nothing", release.commit,
  )
  return None


def _stable_release_refspecs(release: platform_channel.FinishedRelease) -> list[str]:
  return [
    _STABLE_FETCH_REFSPEC,
    f"+refs/tags/{release.version}:{_STABLE_VERSION_PREFIX}{release.version}",
  ]


def _record_stable_release(
  repo: Path, release: platform_channel.FinishedRelease | None,
) -> None:
  """Point the clone at the newest finished release a check proved, or at none.

  ``release`` was fetched with ``_stable_release_refspecs``. The fetched tag
  must still name the commit the release file records, or the release is
  forgotten like one that was never published. Whether the commit is on
  ``stable`` and carries what is installed is judged on every read
  (``_stable_wait_reason``), so status needs no network.

  The release, its image digest and its version name are one decision, made in
  one Git ref transaction: every ref changes or none does. A ref that cannot be
  locked (the release ref, or a leftover name) fails the check
  (``release_record_failed``) with the earlier release, digest and version
  exactly as they were, still usable together.
  """
  named = f"{_STABLE_VERSION_PREFIX}{release.version}" if release else None
  if named and _rev(repo, named) != release.commit:
    log.warning("platform: release %s moved while it was fetched", release.version)
    named = None
  image = (
    f"{_STABLE_IMAGE_PREFIX}{release.image_digest.removeprefix('sha256:')}"
    if named else None
  )
  commands = []
  if named:
    commands += [
      f"update {_STABLE_RELEASE_REF} {release.commit}", f"update {image} {release.commit}",
    ]
  elif _rev(repo, _STABLE_RELEASE_REF):
    commands.append(f"delete {_STABLE_RELEASE_REF}")
  held = _git(
    "for-each-ref", "--format=%(refname)",
    _STABLE_VERSION_PREFIX, _STABLE_IMAGE_PREFIX, repo=repo,
  ).stdout.split()
  commands += [f"delete {ref}" for ref in held if ref not in (named, image)]
  if not commands:
    return
  try:
    _git(
      "update-ref", "--stdin",
      stdin="start\n" + "".join(f"{line}\n" for line in commands) + "prepare\ncommit\n",
      repo=repo,
    )
  except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
    raise PlatformUpdateError("release_record_failed") from exc


def _update_source_tip(repo: Path) -> str:
  """Require readable source before reporting update availability or completion."""
  if not (repo / ".git").exists():
    raise PlatformUpdateError("platform_repo_missing")
  if not _has_origin(repo):
    raise PlatformUpdateError("platform_origin_missing")
  tip = _rev(repo, "HEAD")
  if not tip:
    raise PlatformUpdateError("platform_source_unavailable")
  return tip


def applied_release_sha(repo: Path = PLATFORM_REPO) -> str:
  """Prove Finish's official target is already present in the served history.

  A recorded upstream ref is a reconciliation marker, not proof of containment:
  an owner can reset the served branch independently. Never turn Finish into a
  source update merely because that marker survived the reset.
  """
  with _reconcile_flock():
    current = _update_source_tip(repo)
    for candidate in (_followed_release(repo).sha, recorded_upstream_sha(repo)):
      if candidate and _is_ancestor(repo, candidate, current):
        # Source that already holds newer official commits (merged outside an
        # update) needs a newer image than this release's; Finish cannot name
        # one, and the update to the newer release installs it.
        newer = _contained_official_source(repo)
        if newer and newer != candidate and _is_ancestor(repo, candidate, newer):
          break
        return candidate
    raise PlatformUpdateError("applied_release_unavailable")


def _contained_official_source(repo: Path) -> str | None:
  """The newest official commit the checkout contains, or None."""
  return _official_source_within(repo, _followed_release(repo).sha)


def _official_source_within(repo: Path, known: str | None) -> str | None:
  """The newest commit of ``known``'s history the checkout contains, or None.

  Official history is what the newest known release descends from; its merge
  base with the checkout is the latest official source the checkout holds,
  even when a stale upstream marker lags it or a newer release is fetched but
  not installed. A recorded upstream the checkout contains that is newer
  (installed from outside the tracking ref) wins.
  """
  head = _rev(repo, "HEAD")
  if not head:
    return None
  base = _git(
    "merge-base", head, known, repo=repo, check=False,
  ).stdout.strip() if known else ""
  upstream = recorded_upstream_sha(repo)
  if upstream and not _is_ancestor(repo, upstream, head):
    upstream = None
  if base and upstream:
    return upstream if _is_ancestor(repo, base, upstream) else base
  return base or upstream


def _parse_legacy_activation_marker(raw: str) -> _ActivationMarker | None:
  """Translate a pre-v2 activation marker during the one-way boot cutover."""
  try:
    parsed = json.loads(raw)
  except json.JSONDecodeError:
    if re.fullmatch(r"[0-9a-fA-F]{40}", raw) is None:
      return None
    return {
      "version": 2,
      "target_sha": raw.lower(),
      "upstream_sha": None,
      "paths": ["backend/app"],
      "image_paths": [],
    }
  if not isinstance(parsed, dict):
    return None
  if parsed.get("version") not in (None, 1):
    return None
  target = str(parsed.get("target_sha") or "").strip()
  paths = parsed.get("paths")
  if re.fullmatch(r"[0-9a-fA-F]{40}", target) is None or not isinstance(paths, list):
    return None
  clean_paths = sorted({str(path).strip() for path in paths if str(path).strip()})
  return {
    "version": 2,
    "target_sha": target.lower(),
    "upstream_sha": None,
    "paths": clean_paths,
    "image_paths": [],
  }


def _normalize_activation_marker() -> None:
  """Replace the old bare-SHA/v1 shapes before current runtime reads them."""
  # A selectively restored marker is newer evidence than this derived proof.
  # Rebuild the receipt only after the marker present on this boot passes the
  # current parser; never let a stale receipt bypass normalization.
  ACTIVATION_V2_CUTOVER_RECEIPT.unlink(missing_ok=True)
  try:
    raw = RESTART_NEEDED_FLAG.read_text(encoding="utf-8").strip()
  except FileNotFoundError:
    _atomic_write_text(ACTIVATION_V2_CUTOVER_RECEIPT, "v2")
    return
  if not raw:
    RESTART_NEEDED_FLAG.unlink(missing_ok=True)
    _atomic_write_text(ACTIVATION_V2_CUTOVER_RECEIPT, "v2")
    return
  if _read_activation_marker() is not None:
    _atomic_write_text(ACTIVATION_V2_CUTOVER_RECEIPT, "v2")
    return
  migrated = _parse_legacy_activation_marker(raw)
  if migrated is None:
    return
  _write_activation_marker(
    migrated["target_sha"], migrated["paths"],
    upstream_sha=migrated["upstream_sha"],
    image_paths=migrated["image_paths"],
  )
  if _read_activation_marker() is not None:
    _atomic_write_text(ACTIVATION_V2_CUTOVER_RECEIPT, "v2")


def _read_activation_marker() -> _ActivationMarker | None:
  """Read the current v2 activation marker; boot owns older normalization."""
  try:
    parsed = json.loads(RESTART_NEEDED_FLAG.read_text(encoding="utf-8"))
  except (FileNotFoundError, OSError, json.JSONDecodeError):
    return None
  if not isinstance(parsed, dict) or parsed.get("version") != 2:
    return None
  target = str(parsed.get("target_sha") or "").strip()
  paths = parsed.get("paths")
  raw_image_paths = parsed.get("image_paths")
  upstream = parsed.get("upstream_sha")
  clean_upstream = str(upstream or "").strip()
  if (
    re.fullmatch(r"[0-9a-fA-F]{40}", target) is None
    or not isinstance(paths, list)
    or not paths
    or not all(isinstance(path, str) and path.strip() for path in paths)
    or not isinstance(raw_image_paths, list)
    or not all(isinstance(path, str) and path.strip() for path in raw_image_paths)
    or (clean_upstream and re.fullmatch(
      r"[0-9a-fA-F]{40}", clean_upstream,
    ) is None)
  ):
    return None
  clean_paths = sorted({path.strip() for path in paths})
  image_paths = sorted({path.strip() for path in raw_image_paths})
  if any(path not in clean_paths for path in image_paths):
    return None
  return {
    "version": 2,
    "target_sha": target.lower(),
    "upstream_sha": clean_upstream.lower() or None,
    "paths": clean_paths,
    "image_paths": image_paths,
  }


def _protected_runtime_status(
  repo: Path = PLATFORM_REPO,
) -> runtime_provenance.RuntimeParity:
  return runtime_provenance.protected_runtime_status(
    repo / "backend" / "runtime",
  )


def local_image_changes(
  expected_sha: str | None = None,
  repo: Path = PLATFORM_REPO,
  *,
  local_change_base: str | None = None,
) -> list[str]:
  """Local image-owned changes the official target's image will not run.

  Updates install the official image for their release, so a local-only
  Dockerfile, package-list, bootstrap-script, or protected-runtime change is
  not active after one. The change stays in the checkout, and the update
  reports it so an agent can restore what it did another way. It never
  blocks the update: finishing updates must not depend on local changes.
  """
  marker = _read_activation_marker()
  covered = set(marker["image_paths"]) if marker else set()
  pending = list(marker["paths"]) if marker else []

  # Activation markers record intended work, not the commits an agent made
  # directly.  When the caller supplies the official replacement target,
  # verify parity against the histories themselves: every path whose desired
  # local content differs from the official target (local Dockerfile,
  # dependency-lock, bootstrap-script, or seeded-skill commits never write a
  # marker, yet the official image would silently replace them).  This catches
  # lost/cleared/stale markers without blocking a replacement whose exact
  # official image will repair the drift.  A failed diff (e.g. an unfetched
  # target) adds nothing here; the replacement controller independently fails
  # closed on unverifiable provenance.
  head = _rev(repo, _local_branch(repo)) if expected_sha else None
  working_paths: set[str] = set()
  if head:
    # A reviewed target may be ahead of the applied tree. Diffing target to
    # head would mislabel the incoming official Dockerfile/runtime changes as
    # local drift. The reviewed path supplies the proven merge base so only
    # the local side is considered; ordinary rebuilds keep expected..head.
    drift = _git(
      "diff", "--name-only", "--no-renames",
      local_change_base or expected_sha, head, repo=repo, check=False,
    )
    if drift.returncode == 0:
      pending.extend(
        line.strip() for line in drift.stdout.splitlines() if line.strip()
      )
    working = _git(
      "diff", "--name-only", "--no-renames", "HEAD", "--",
      repo=repo, check=False,
    )
    if working.returncode == 0:
      working_paths.update(
        line.strip() for line in working.stdout.splitlines() if line.strip()
      )
    untracked = _git(
      "ls-files", "--others", "--exclude-standard",
      repo=repo, check=False,
    )
    if untracked.returncode == 0:
      working_paths.update(
        line.strip() for line in untracked.stdout.splitlines() if line.strip()
      )
    pending.extend(working_paths)

  image_pending: list[str] = []
  for path in sorted(set(pending)):
    impact = platform_activation.classify_activation(
      [path], deployment="self_hosted",
    )
    if (
      impact["level"]
      == platform_activation.ActivationLevel.IMAGE_REBUILD.value
    ):
      image_pending.append(path)

  # Actual content parity with the target is authoritative whenever both
  # revisions are known. A newer official image may legitimately advance a
  # marker-covered path, though, so preserve that coverage when the current
  # local bytes still match the marker's official upstream and the replacement
  # target descends from it. This distinguishes incoming official changes from
  # real local drift without letting stale marker coverage excuse an
  # unrelated release.
  if expected_sha and head:
    exact_target_coverage = set(_paths_matching_upstream(
      repo, head, expected_sha, image_pending,
    ))
    marker_upstream = marker["upstream_sha"] if marker else None
    carried_marker_coverage: set[str] = set()
    if marker_upstream and _is_ancestor(repo, marker_upstream, expected_sha):
      carried_marker_coverage.update(_paths_matching_upstream(
        repo,
        head,
        marker_upstream,
        [path for path in image_pending if path in covered],
      ))
    # A reviewed target may already contain the local change while also
    # changing the same file further; the head bytes then differ even though
    # the update loses nothing. Judge the merged file, not the head file.
    if local_change_base:
      exact_target_coverage.update(
        path for path in image_pending
        if _local_change_in_target(repo, local_change_base, head, expected_sha, path)
      )
    # A target/head match says nothing about uncommitted bytes. Keep reporting
    # those paths until the owner commits or reverts them.
    covered = (exact_target_coverage | carried_marker_coverage) - working_paths
  return sorted(path for path in image_pending if path not in covered)


def reviewed_container_rebuild_plan(
  *,
  plan_id: str,
  current_sha: str,
  target_sha: str,
  image_digest: str | None,
  repo: Path = PLATFORM_REPO,
) -> PlatformReviewedRebuild:
  """Validate an immutable image review without mutating the served checkout."""
  with _reconcile_flock():
    _validate_update_plan(
      repo,
      plan_id=plan_id,
      current_sha=current_sha,
      target_sha=target_sha,
      image_digest=image_digest,
    )
    base = _git(
      "merge-base", current_sha, target_sha, repo=repo, check=False,
    ).stdout.strip() or current_sha
    # The owner reviewed this with the host's evidence; the request is
    # judged by the same evidence, never on a boot path.
    incoming_activation = _incoming_activation_impact(
      repo, base, target_sha, read_host=True,
    )
    activation = _owed_activation(repo, base, target_sha, read_host=True)
    return PlatformReviewedRebuild(
      target_sha=target_sha,
      image_digest=image_digest,
      local_base_sha=base,
      activation=activation,
      incoming_activation=incoming_activation,
    )


def _write_activation_marker(
  target_sha: str,
  paths: list[str],
  *,
  upstream_sha: str | None = None,
  image_paths: list[str] | None = None,
) -> None:
  clean_paths = sorted({path.strip() for path in paths if path.strip()})
  if not clean_paths:
    RESTART_NEEDED_FLAG.unlink(missing_ok=True)
    return
  clean_image_paths = sorted({
    path.strip() for path in (image_paths or [])
    if path.strip() in clean_paths
  })
  _atomic_write_text(RESTART_NEEDED_FLAG, json.dumps({
    "version": 2,
    "target_sha": target_sha or "",
    "upstream_sha": upstream_sha or "",
    "paths": clean_paths,
    "image_paths": clean_image_paths,
  }, separators=(",", ":")))


def _local_change_in_target(
  repo: Path, base: str, head: str, target: str, path: str,
) -> bool:
  """Whether merging this path's local change into ``target`` changes nothing."""
  merged = _git(
    "merge-file", "-p", "--object-id",
    f"{target}:{path}", f"{base}:{path}", f"{head}:{path}",
    repo=repo, check=False,
  )
  if merged.returncode != 0:
    return False
  official = _git("show", f"{target}:{path}", repo=repo, check=False)
  return official.returncode == 0 and merged.stdout == official.stdout


def _paths_matching_upstream(
  repo: Path,
  target_sha: str,
  upstream_sha: str | None,
  paths: list[str],
) -> list[str]:
  """Paths whose desired local content is exactly the upstream tree content."""
  if not target_sha or not upstream_sha:
    return []
  matching: list[str] = []
  for path in paths:
    result = _git(
      "diff", "--quiet", target_sha, upstream_sha, "--", path,
      repo=repo, check=False,
    )
    if result.returncode == 0:
      matching.append(path)
  return matching


def mark_activation_needed(
  target_sha: str,
  paths: list[str],
  *,
  upstream_sha: str | None = None,
  repo: Path = PLATFORM_REPO,
) -> None:
  """Persist activation work, preserving any earlier host/image remainder."""
  existing = _read_activation_marker()
  carried = existing["paths"] if existing else []
  combined = sorted({*[str(path) for path in carried], *[str(path) for path in paths]})
  covered = _paths_matching_upstream(
    repo, target_sha, upstream_sha, combined,
  )
  _write_activation_marker(
    target_sha,
    combined,
    upstream_sha=upstream_sha,
    image_paths=covered,
  )


def _served_platform_sha() -> str | None:
  """Commit the running uvicorn imported from /data/platform, or None.

  ``/api/version`` already reports these sentinels. The updater reads the same
  files so Settings can notice the common agent-edit case: the platform checkout
  advanced after boot, but the live Python process is still running old modules.
  """
  try:
    if SERVING_SOURCE_FILE.read_text().strip() != "platform":
      return None
    sha = SERVING_SHA_FILE.read_text().strip()
  except Exception:
    return None
  return sha or None


def source_contains_image_release(
  repo: Path, source_sha: str | None, image_sha: str | None,
) -> bool:
  """Prove image/source pairing without requiring identical merge SHAs.

  Image identity comes from immutable build metadata. Missing source identity
  or Git objects cannot borrow proof from HEAD or a reconciliation marker.
  This is completion evidence, not a boot guard: image-only recovery may run
  older compatible source until its ordinary reviewed source update lands.
  """
  if not all(
    isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha)
    for sha in (source_sha, image_sha)
  ):
    return False
  try:
    return _is_ancestor(repo, image_sha, source_sha, timeout=5)
  except (OSError, subprocess.SubprocessError):
    return False


def serves_image_release(
  repo: Path, served_sha: str | None, image_sha: str | None,
  *, activation: PlatformActivationImpact | None = None,
) -> bool | None:
  """Whether the source this server serves contains the image's release.

  Either the served commit contains it, or HEAD does and nothing since the
  served commit is owed activation. That answer comes only from
  :func:`_platform_activation_impact` over the caller's served-to-HEAD diff
  (``activation`` when the caller has it), so an unknown served commit is
  never live. ``/api/version`` skips the diff when the served commit already
  contains the image. None for an unstamped image.
  """
  if not (isinstance(image_sha, str) and re.fullmatch(r"[0-9a-f]{40}", image_sha)):
    return None
  if source_contains_image_release(repo, served_sha, image_sha):
    return True
  if not served_sha:
    return False
  head = _rev(repo, "HEAD")
  if not source_contains_image_release(repo, head, image_sha):
    return False
  if activation is None:
    activation = _platform_activation_impact(
      repo, served_to_head=_activation_paths_between(repo, served_sha, head),
      read_host=True,
    )
  return activation["level"] == platform_activation.ActivationLevel.LIVE.value


def _activation_paths_between(
  repo: Path, before: str | None, after: str | None,
) -> list[str]:
  """Repo-relative paths changed between two commits, failing closed to the
  backend runtime (``backend/app``) when either side is unknown or the diff
  cannot be read.

  ``--no-renames`` so a file moved OUT of a runtime dir (``git mv backend/app/x
  docs/x``) shows BOTH the deleted source and the added destination — otherwise
  rename detection reports only the destination and the classifier would miss
  that the served backend lost a module.
  """
  if before == after:
    return []
  if not before or not after:
    return ["backend/app"]
  proc = _git(
    "diff", "--name-only", "--no-renames", before, after, repo=repo, check=False,
  )
  if proc.returncode != 0:
    return ["backend/app"]
  return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


_PYTHON_DEPENDENCY_INPUTS = (
  "backend/requirements.txt",
  "backend/requirements.lock",
)


_PYTHON_LOCK_INPUT = "backend/requirements.lock"


def _git_blob(repo: Path, rev: str, path: str) -> bytes | None:
  """Exact bytes of one immutable ``rev:path`` object, or None."""
  try:
    blob = subprocess.run(
      ["git", "-C", str(repo), "show", f"{rev}:{path}"],
      capture_output=True,
      check=False,
      timeout=_GIT_TIMEOUT,
      env=_scrubbed_git_env(repo),
    )
  except (OSError, subprocess.SubprocessError):
    return None
  return blob.stdout if blob.returncode == 0 else None


def _lock_entries(lock: bytes) -> dict[str, frozenset[str]] | None:
  """A pip lock's requirement entries, each with its accepted artifact hashes.

  Each logical (backslash-continued) line is keyed by every token except
  ``--hash=...`` and comments, so any change to a name, version, marker,
  extra, or pip option is a different entry. Undecodable input fails closed.
  """
  try:
    text = lock.decode("utf-8")
  except UnicodeDecodeError:
    return None
  entries: dict[str, frozenset[str]] = {}
  for logical in re.sub(r"\\\r?\n", " ", text).splitlines():
    tokens = re.sub(r"(^|\s)#.*$", "", logical).split()
    key = " ".join(token for token in tokens if not token.startswith("--hash="))
    if key:
      hashes = {token for token in tokens if token.startswith("--hash=")}
      entries[key] = entries.get(key, frozenset()) | hashes
  return entries


def image_installs_python_input(
  repo: Path, path: str, content: bytes | None,
) -> bool:
  """Whether this image already installs one Python package input's ``content``.

  The image records each input's hash. ``requirements.txt`` must match it
  exactly. The lock may also keep the same entries and only add artifact
  hashes (for example another platform's wheel): the image's own lock is
  recovered from its build commit and proven against the recorded hash, so a
  mutable or missing object never stands in for the installed environment.
  A dropped or replaced hash is not installed: it can revoke the artifact the
  image holds. Missing provenance or content fails closed.
  """
  baked = _build_info().get("image_inputs")
  expected = baked.get(path) if isinstance(baked, dict) else None
  if content is None or not isinstance(expected, str):
    return False
  if hashlib.sha256(content).hexdigest() == expected:
    return True
  if path != _PYTHON_LOCK_INPUT:
    return False
  image = frozen_image_sha()
  image_lock = _git_blob(repo, image, path) if image else None
  if image_lock is None or hashlib.sha256(image_lock).hexdigest() != expected:
    return False
  installed, wanted = _lock_entries(image_lock), _lock_entries(content)
  return (
    installed is not None and wanted is not None
    and installed.keys() == wanted.keys()
    and all(installed[key] <= wanted[key] for key in installed)
  )


def _served_bytes(repo: Path, path: str) -> bytes | None:
  try:
    return (repo / path).read_bytes()
  except OSError:
    return None


def _without_python_inputs_installed_for(
  repo: Path, paths: list[str], commit: str | None,
) -> list[str]:
  """``paths`` minus the Python package inputs when this image already installs
  every one of them as ``commit`` declares; otherwise (including an
  unresolvable commit) they stay owed."""
  if not commit or _rev(repo, commit) != commit or not all(
    image_installs_python_input(repo, path, _git_blob(repo, commit, path))
    for path in _PYTHON_DEPENDENCY_INPUTS
  ):
    return paths
  return [path for path in paths if path not in _PYTHON_DEPENDENCY_INPUTS]


def _without_certified_host_helper(
  repo: Path, paths: list[str], release: str | None,
) -> list[str]:
  """Drop the helper migration marker once the host has done that work.

  Reinstalling the helper is host work the container cannot perform, but the
  host's root-owned status certifies the protocol its last completed install
  provides, the same evidence that gates replacement dispatch. Status or a
  requirement that cannot be read keeps the work owed.

  Only owner-facing status and reviews ask (``read_host=True``). Boot, record
  and finalize paths never do: they run from the image's boot closure, which
  does not include deployment_control, and the marker must keep recording
  the requirement anyway.
  """
  marker = platform_activation.HOST_HELPER_REQUIREMENT_PATH
  if marker not in paths:
    return paths
  from app import deployment_control  # it imports this module

  release = release or _contained_official_source(repo)
  if not deployment_control.host_helper_meets_release(release, repo):
    return paths
  return [path for path in paths if path != marker]


def _incoming_activation_impact(
  repo: Path,
  before: str | None,
  target_sha: str | None,
  *,
  read_host: bool = False,
) -> PlatformActivationImpact:
  """Classify target work that is not already proven active in this image.
  ``read_host`` also discounts host work the host certifies as done."""
  paths = _without_python_inputs_installed_for(
    repo, _activation_paths_between(repo, before, target_sha), target_sha,
  )
  if read_host:
    paths = _without_certified_host_helper(repo, paths, target_sha)
  return platform_activation.classify_activation(paths)


def _owed_activation(
  repo: Path, before: str, target: str, *, release: str | None = None,
  read_host: bool = False,
) -> PlatformActivationImpact:
  """Everything the running process owes once it serves ``target``: its
  still-pending activation plus the changes from ``before``. Image work is
  judged against the official ``release`` ``target`` carries (``target``
  itself unless it is a prepared local revision on top of one). ``read_host``
  (reviews only) also discounts host work the host certifies as done."""
  paths, served_restart = _pending_activation_work(
    repo, release=release or target,
    additional_served_paths=_activation_paths_between(repo, before, target),
  )
  owed_paths = _without_python_inputs_installed_for(repo, paths, target)
  if read_host:
    owed_paths = _without_certified_host_helper(repo, owed_paths, release or target)
  return platform_activation.classify_activation(
    owed_paths,
    served_restart_paths=served_restart,
  )


def activation_changes_python_dependencies(
  impact: PlatformActivationImpact,
) -> bool:
  """Whether one classified change set introduces Python package inputs."""
  return any(
    reason.get("code") == "python_dependencies"
    for reason in impact.get("reasons", [])
    if isinstance(reason, dict)
  )


def _changes_python_dependencies(
  repo: Path, before: str | None, after: str | None,
) -> bool:
  return activation_changes_python_dependencies(
    _incoming_activation_impact(repo, before, after),
  )


def _image_work_owed(
  repo: Path, paths: list[str], release: str | None,
) -> list[str]:
  """``paths`` minus the image-owned files this image already runs as the
  official ``release`` has them.

  An official image only ever carries the official release's image inputs,
  so image work is owed exactly where that release differs from what this
  image runs. A local edit to an image-owned file stays in the checkout
  (:func:`local_image_changes` reports it), but no official replacement can
  run it: counting it as owed would ask for a replacement that changes
  nothing, forever, or hold the update back for it. Without a resolvable
  release or the image's input record, every path stays owed.
  """
  baked = _build_info().get("image_inputs")
  if not release or not isinstance(baked, dict) or not baked:
    return paths
  if not _rev(repo, release):
    return paths
  return [
    path for path in paths
    if not (
      platform_activation.path_is_image_owned(path)
      and _image_runs(repo, path, baked, _git_blob(repo, release, path))
    )
  ]


def _image_runs(
  repo: Path, path: str, baked: dict, content: bytes | None,
) -> bool:
  """Whether this image runs ``content`` for one image input: the exact
  recorded bytes (absent when both are absent), or Python package inputs it
  installs."""
  if path in _PYTHON_DEPENDENCY_INPUTS:
    return image_installs_python_input(repo, path, content)
  if path in platform_activation.IMAGE_PLATFORM_BOOT_MODULES and path not in baked:
    image = frozen_image_sha()
    if not image:
      return False
    image_content = _git_blob(repo, image, path)
    if image_content is None:
      return False
    try:
      baked_content = (BAKED_PLATFORM_REPO / path).read_bytes()
    except OSError:
      return False
    # Only the newly declared boot keys need compatibility with existing image
    # records. Never borrow served bytes, override a recorded hash, or accept
    # an absent source blob as proof of what this image executes.
    return baked_content == image_content and content == baked_content
  expected = baked.get(path)
  if content is None:
    return expected is None
  return (
    isinstance(expected, str)
    and expected == hashlib.sha256(content).hexdigest()
  )


def _pending_activation_work(
  repo: Path = PLATFORM_REPO,
  *,
  served_to_head: list[str] | None = None,
  release: str | None = None,
  additional_served_paths: list[str] | tuple[str, ...] = (),
) -> tuple[list[str], list[str]]:
  """Return owed paths and independently owed served boot-module restarts.

  ``served_to_head`` avoids a repeated diff when the caller has it already;
  ``additional_served_paths`` projects an update's before-to-target diff into
  the same provenance check. Image work is judged against the exact official
  ``release``, never the prepared local commit.
  """
  marker = _read_activation_marker()
  paths = list(marker["paths"]) if marker else []
  # A deployed protected module that is not the image's own is damage, not a
  # local customization: it stays owed whatever the release says.
  damaged: list[str] = []
  for path in runtime_provenance.activation_paths(
    _protected_runtime_status(repo),
  ):
    (paths if _deployed_runtime_is_image_own(path) else damaged).append(path)
  if served_to_head is None:
    served = _served_platform_sha()
    if served:
      try:
        head = _rev(repo, _local_branch(repo))
      except Exception:
        head = None
      served_to_head = _activation_paths_between(repo, served, head)
  # Only the served-source diffs say whether the server still has to load a
  # boot module. The marker cannot: boot keeps a local boot-module edit there
  # as image work after the restart that loaded it.
  served_paths = [*(served_to_head or []), *additional_served_paths]
  paths.extend(served_paths)
  paths.extend(image_input_drift(repo) or [])
  owed = _image_work_owed(
    repo, [str(path) for path in paths if str(path)],
    release or _contained_official_source(repo),
  )
  return sorted({*owed, *damaged}), _served_boot_restart(served_paths, owed)


def _served_boot_restart(served_paths: list[str], image_owed: list[str]) -> list[str]:
  """Changed boot modules whose official image input is already satisfied, so
  only a server restart is owed to load their served source."""
  return sorted({
    path for path in served_paths
    if path in platform_activation.IMAGE_PLATFORM_BOOT_MODULES
    and path not in image_owed
  })


def _deployed_runtime_is_image_own(path: str) -> bool:
  """Whether the deployed copy of one protected-runtime path is exactly what
  the running image recorded for it. Unknown fails closed."""
  prefix = "backend/runtime/"
  baked = _build_info().get("image_inputs")
  if not path.startswith(prefix) or not isinstance(baked, dict) or not baked:
    return False
  expected = baked.get(path)
  deployed = runtime_provenance.deployed_runtime_root() / path[len(prefix):]
  try:
    # Never follow a link or open a FIFO: only the image's own regular file
    # counts, and anything else stays owed as damage.
    descriptor = os.open(deployed, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
  except FileNotFoundError:
    return expected is None
  except OSError:
    return False
  try:
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
      return False
    digest = hashlib.sha256()
    while chunk := os.read(descriptor, 65536):
      digest.update(chunk)
  finally:
    os.close(descriptor)
  return expected == digest.hexdigest()


def _build_info() -> dict:
  path = Path(os.environ.get("MOBIUS_BUILD_INFO_PATH", "/app/build-info.json"))
  try:
    data = json.loads(path.read_text(encoding="utf-8"))
  except Exception:
    return {}
  return data if isinstance(data, dict) else {}


def image_lineage() -> frozenset[str]:
  """Every commit the running image's source descends from, recorded at build.

  The served checkout cannot prove image ancestry by itself: images seed a
  shallow clone, and a container-only upgrade fetches nothing. Empty when the
  image recorded no lineage, so callers fall back to their checkout's proof.
  """
  path = Path(os.environ.get("MOBIUS_IMAGE_LINEAGE_PATH", "/app/platform-lineage"))
  try:
    text = path.read_text(encoding="ascii")
  except (OSError, UnicodeError):
    return frozenset()
  return frozenset(
    sha for sha in text.split() if re.fullmatch(r"[0-9a-f]{40}", sha)
  )


def frozen_image_sha() -> str | None:
  """The running image's own source commit, from its frozen build record.

  Never settings or the environment: a deployment can override those, and
  this identity decides which image may swap in an image-requiring update.
  """
  sha = str(_build_info().get("sha") or "").strip().lower()
  return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None


def image_activates_updates() -> bool:
  """Whether this boot's image ran its own boot transaction.

  Such an image swaps in an update that needs it only when it boots as that
  update's target, and reverts it when booted as any other image, so the
  running server can leave that swap to the new image and allow updates that
  change Python packages. Images without the transaction swapped these
  updates at the old container's cutover instead; remove this gate once no
  supported image predates the transaction.
  """
  try:
    marker = BOOT_TRANSACTION_MARKER.read_text(encoding="utf-8").strip()
  except OSError:
    return False
  return marker == str(BOOT_PROTOCOL)


def image_input_drift(repo: Path = PLATFORM_REPO) -> list[str] | None:
  """Image inputs whose served source no longer matches the running image.

  The image records the hash of every input it was built from
  (``build-info.json`` ``image_inputs``). Comparing those with the same paths
  in the served checkout, with successful container-local dependency installs
  accounted for, says whether this container still matches its source. The
  classifier then turns each differing path into its activation level.
  Returns None when the running image predates the record.
  """
  baked = _build_info().get("image_inputs")
  if not isinstance(baked, dict) or not baked:
    return None
  try:
    current = platform_activation.image_input_hashes(repo)
  except OSError:
    return None
  # The image build can leave generated output inside broad baked-runtime
  # prefixes (for example frontend assets and Python bytecode).  Those files
  # are not authored source and may differ from the live checkout even when
  # its Git state is clean.  Compare tracked files plus intentionally
  # unignored local additions; ignored build output must not manufacture a
  # permanent image-rebuild warning.  A Git failure keeps the older
  # fail-closed comparison rather than hiding possible source drift.
  authored = _git(
    "ls-files", "--cached", "--others", "--exclude-standard", "-z",
    repo=repo, check=False,
  )
  # A running image can record a path that the current classifier has since
  # moved to served source; that stale entry must not manufacture a permanent
  # warning. Keep every current input plus baked paths that the classifier still
  # owns, including a tracked image-owned file deleted from the served tree.
  candidates = set(current) | {
    path for path in baked if platform_activation.path_is_image_owned(path)
  }
  if authored.returncode == 0:
    candidates &= {
      path for path in authored.stdout.split("\0") if path
    }
  # Successful frontend installs replace the image baseline only for the exact
  # lock bytes they installed. Python dependencies remain image-owned.
  installed = _dependency_receipt()
  return sorted(
    path for path in candidates
    if (
      installed[path] != current.get(path) if path in installed
      else not _image_runs(repo, path, baked, _served_bytes(repo, path))
    )
  )


def _platform_activation_impact(
  repo: Path = PLATFORM_REPO,
  *,
  served_to_head: list[str] | None = None,
  release: str | None = None,
  read_host: bool = False,
) -> PlatformActivationImpact:
  """What the running process still owes. ``read_host`` (status and reviews
  only) also discounts host work the host certifies as done."""
  paths, served_restart = _pending_activation_work(
    repo, served_to_head=served_to_head, release=release,
  )
  if read_host:
    paths = _without_certified_host_helper(repo, paths, release)
  return platform_activation.classify_activation(
    paths, served_restart_paths=served_restart,
  )


def _complete_boot_activation(repo: Path) -> None:
  """Retire activation work this boot can prove complete.

  A fresh server always satisfies ``server_restart``.  A new image identity
  that contains the applied target proves only matching image work complete.
  Proxy reload and host maintenance remain explicit because the container
  cannot observe or control those external planes. The marker keeps the
  helper requirement; only status and reviews discount it against the host's
  certified helper (``_without_certified_host_helper``), never this boot step.
  """
  marker = _read_activation_marker()
  if not marker:
    RESTART_NEEDED_FLAG.unlink(missing_ok=True)
    return
  paths = marker["paths"]
  target = marker["upstream_sha"] or marker["target_sha"]
  build = current_build_sha()
  build_contains_target = bool(
    target and build and (_rev(repo, build) or "")
    and _is_ancestor(repo, target, build)
  )
  completed_by_image = {
    platform_activation.ActivationLevel.IMAGE_REBUILD.value,
  }
  remaining: list[str] = []
  for path in paths:
    level = platform_activation.classify_activation([path])["level"]
    if level in {
      platform_activation.ActivationLevel.LIVE.value,
      platform_activation.ActivationLevel.SERVER_RESTART.value,
    }:
      continue
    if (
      build_contains_target
      and path in marker["image_paths"]
      and level in completed_by_image
    ):
      continue
    remaining.append(str(path))
  _write_activation_marker(
    marker["target_sha"],
    remaining,
    upstream_sha=marker["upstream_sha"],
    image_paths=[
      path for path in marker["image_paths"] if path in remaining
    ],
  )


# npm can be slow on a small self-hosted box fetching packages; keep the bound
# generous but finite so a wedged frontend install still fails closed.
_FRONTEND_DEPENDENCY_TIMEOUT = 900
_FRONTEND_DEPENDENCY_INPUTS = ("frontend/package.json", "frontend/package-lock.json")


def _dependency_receipt() -> dict[str, str]:
  try:
    receipt = json.loads(DEPENDENCY_RECEIPT_PATH.read_text())
  except (OSError, ValueError):
    return {}
  if not isinstance(receipt, dict):
    return {}
  allowed = set(_FRONTEND_DEPENDENCY_INPUTS)
  return {
    path: digest for path, digest in receipt.items()
    if path in allowed and isinstance(digest, str)
  }


def _record_dependency_inputs(repo: Path, paths: tuple[str, ...], *, installed: bool) -> None:
  receipt = _dependency_receipt()
  for path in paths:
    source = repo / path
    # Empty is deliberately not the baked baseline: a partial install can
    # have changed packages even when source later returns to the image lock.
    receipt[path] = ""
    if installed:
      receipt.pop(path)
      if source.is_file():
        receipt[path] = hashlib.sha256(source.read_bytes()).hexdigest()
  _atomic_write_text(DEPENDENCY_RECEIPT_PATH, json.dumps(receipt, sort_keys=True))


def _sync_frontend_dependencies(repo: Path) -> tuple[bool, str]:
  """Install the locked frontend deps in place — the SAME command the image build
  runs (``npm ci --ignore-scripts``), just before the frontend rebuild so
  the build sees the new ``node_modules``.

  Returns ``(ok, error_tail)`` and never raises for an operational failure.
  """
  frontend = repo / "frontend"
  if not (frontend / "package-lock.json").is_file():
    return True, ""
  try:
    _record_dependency_inputs(repo, _FRONTEND_DEPENDENCY_INPUTS, installed=False)
    node_modules = frontend / "node_modules"
    if node_modules.is_symlink():
      target = node_modules.resolve(strict=False)
      if target != BAKED_FRONTEND_NODE_MODULES.resolve(strict=False):
        return False, (
          "frontend node_modules is an unexpected symlink; refusing to let "
          f"npm ci replace its target ({target})"
        )
      # Leave no missing-path window for the frontend watcher to relink the
      # baked tree before npm starts.  Once detached, candidate failure and
      # rollback both reuse this writable real directory.
      node_modules.unlink()
      node_modules.mkdir()
    proc = subprocess.run(
      ["npm", "ci", "--ignore-scripts"],
      cwd=str(frontend),
      capture_output=True,
      text=True,
      timeout=_FRONTEND_DEPENDENCY_TIMEOUT,
    )
  except (subprocess.TimeoutExpired, OSError) as exc:
    return False, repr(exc)[-_ERROR_EXCERPT_CHARS:]
  if proc.returncode != 0:
    detail = (proc.stderr or proc.stdout or "npm ci failed").strip()
    return False, detail[-_ERROR_EXCERPT_CHARS:]
  try:
    _record_dependency_inputs(repo, _FRONTEND_DEPENDENCY_INPUTS, installed=True)
  except OSError as exc:
    return False, repr(exc)[-_ERROR_EXCERPT_CHARS:]
  return True, ""


def _hook_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
  """Run one bounded, non-interactive Git plumbing command for hook refresh."""
  return subprocess.run(
    ["git", "-C", str(repo), *args],
    cwd=str(repo),
    env=_scrubbed_git_env(repo),
    capture_output=True,
    timeout=_HOOK_INSTALL_TIMEOUT,
    check=False,
  )


def _hook_command_error(proc: subprocess.CompletedProcess) -> str:
  raw = proc.stderr or proc.stdout or f"exit {proc.returncode}".encode()
  return os.fsdecode(raw).strip()[-_ERROR_EXCERPT_CHARS:]


def _stage_hook_file(hooks_dir: Path, data: bytes) -> Path:
  fd, raw_path = tempfile.mkstemp(prefix=".mobius-hook-", dir=str(hooks_dir))
  path = Path(raw_path)
  try:
    with os.fdopen(fd, "wb") as handle:
      handle.write(data)
      handle.flush()
      os.fchmod(handle.fileno(), 0o755)
      os.fsync(handle.fileno())
    return path
  except Exception:
    path.unlink(missing_ok=True)
    raise


def _read_hook_destination(path: Path) -> tuple[str, object] | None:
  """Snapshot one destination without ever following a hook symlink."""
  try:
    info = path.lstat()
  except FileNotFoundError:
    return None
  if stat.S_ISLNK(info.st_mode):
    return ("symlink", os.readlink(path))
  if not stat.S_ISREG(info.st_mode):
    raise OSError(f"hook destination is not a regular file: {path.name}")
  if info.st_size > _HOOK_MAX_BYTES:
    raise OSError(f"existing hook is unexpectedly large: {path.name}")
  return ("file", (path.read_bytes(), stat.S_IMODE(info.st_mode)))


def _restore_hook_destination(path: Path, previous: tuple[str, object] | None) -> None:
  if previous is None:
    path.unlink(missing_ok=True)
    return
  kind, value = previous
  if kind == "file":
    data, mode = value
    staged = _stage_hook_file(path.parent, data)
    os.chmod(staged, mode)
  else:
    staged = path.parent / f".mobius-hook-link-{os.getpid()}-{path.name}"
    staged.unlink(missing_ok=True)
    os.symlink(value, staged)
  os.replace(staged, path)


def _refresh_git_hooks_impl(repo: Path, source_oid: str) -> str | None:
  """Install allowlisted hooks from one pinned reviewed oid, without executing it."""
  # Preserve the rollout contract of older trees: no committed installer means
  # this checkout predates managed hooks and boot should simply skip refresh.
  enabled = _hook_git(
    repo, "cat-file", "-e", f"{source_oid}:scripts/install-hooks.sh",
  )
  if enabled.returncode != 0:
    return None

  sources: list[tuple[str, bytes]] = []
  for source, destination in _HOOK_SOURCES:
    blob = f"{source_oid}:{source}"
    size_proc = _hook_git(repo, "cat-file", "-s", blob)
    if size_proc.returncode != 0:
      raise OSError(_hook_command_error(size_proc))
    try:
      size = int(size_proc.stdout.strip())
    except (TypeError, ValueError) as exc:
      raise OSError(f"could not size committed hook {source}") from exc
    if size <= 0 or size > _HOOK_MAX_BYTES:
      raise OSError(f"committed hook has invalid size: {source}")
    # `cat-file blob` returns the committed bytes without textconv/filter
    # execution. `git show` is presentation porcelain and may consult local
    # diff-driver configuration, which is not a trusted boot-time code path.
    show = _hook_git(repo, "cat-file", "blob", blob)
    if show.returncode != 0:
      raise OSError(_hook_command_error(show))
    if len(show.stdout) != size or not show.stdout.startswith(b"#!"):
      raise OSError(f"committed hook failed verification: {source}")
    sources.append((destination, show.stdout))

  common = _hook_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
  if common.returncode != 0:
    raise OSError(_hook_command_error(common))
  common_dir = Path(os.fsdecode(common.stdout.strip())).resolve(strict=True)
  hooks_dir = common_dir / "hooks"
  if hooks_dir.is_symlink():
    raise OSError("refusing symlinked git hooks directory")
  hooks_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
  if not hooks_dir.is_dir():
    raise OSError("git hooks path is not a directory")

  lock_path = hooks_dir / ".mobius-refresh.lock"
  with lock_path.open("a+b") as lock_handle:
    try:
      fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
      return ""  # The concurrent refresher owns the same complete operation.

    previous = {
      name: _read_hook_destination(hooks_dir / name)
      for name, _data in sources
    }
    staged: dict[str, Path] = {}
    try:
      for name, data in sources:
        staged[name] = _stage_hook_file(hooks_dir, data)
    except Exception:
      for path in staged.values():
        path.unlink(missing_ok=True)
      raise
    replaced: list[str] = []
    try:
      try:
        for name, _data in sources:
          os.replace(staged[name], hooks_dir / name)
          replaced.append(name)
      except Exception:
        for name in reversed(replaced):
          _restore_hook_destination(hooks_dir / name, previous[name])
        raise
      # A repository-local hooksPath takes effect only after the complete set
      # exists. On refresh each destination changes by atomic inode swap, so a
      # concurrent Git process sees either the previous hook or the new hook,
      # never an absent path.
      configured = _hook_git(
        repo, "config", "--local", "core.hooksPath", str(hooks_dir),
      )
      if configured.returncode != 0:
        raise OSError(_hook_command_error(configured))
    finally:
      for path in staged.values():
        path.unlink(missing_ok=True)
  return ""


def _refresh_git_hooks(repo: Path, source_oid: str | None) -> str | None:
  """Best-effort hook refresh that is total at boot and after committed Apply."""
  if not source_oid:
    return None
  try:
    return _refresh_git_hooks_impl(repo, source_oid)
  except Exception as exc:
    return repr(exc)[:_ERROR_EXCERPT_CHARS]


def _rebuild_frontend(repo: Path, res: ReconcileResult) -> None:
  """Rebuild served frontend assets after a clean update that changed them.

  The live edit watcher sees ordinary file saves, but git checkout/merge during
  the Settings update flow can move frontend files without a reliable watcher
  event. Without this explicit rebuild, ``/data/platform/frontend/src`` advances
  while ``dist`` keeps serving the old bundle.
  """
  try:
    from app.frontend_watcher import rebuild_frontend_now
  except Exception as exc:
    raise RuntimeError("frontend rebuild is unavailable") from exc
  rebuild_frontend_now(
    f"platform update {_short(res.pre_sha)}->{_short(res.new_sha)}",
  )


def _restore_update_dependencies(
  repo: Path, *, frontend_changed: bool,
) -> str:
  """Restore the previous frontend dependency tree after a failed build."""
  failures: list[str] = []
  if frontend_changed:
    lock = "frontend/package-lock.json"
    if not (repo / lock).is_file():
      failures.append(f"{lock}: previous lock unavailable")
    else:
      ok, error = _sync_frontend_dependencies(repo)
      if not ok:
        failures.append(f"{lock}: {error}")
  if not failures:
    return ""
  return (
    "dependency_restore_failed: Source was restored, but its dependencies "
    "could not be restored. Repair them before restarting. " + "; ".join(failures)
  )


def _roll_back_failed_frontend_build(
  repo: Path,
  res: ReconcileResult,
  previous_upstream_sha: str | None,
  error: Exception,
  *,
  frontend_changed: bool,
) -> ReconcileResult:
  """Restore the pre-Apply source generation when its frontend cannot build.

  ``reconcile`` and this rollback run under the same cross-process flock, so no
  startup recovery/check can observe or mutate the intermediate source tree. The
  frontend publisher already keeps the previously served ``dist`` on a failed
  candidate build; resetting the source closes the other half of that invariant.
  """
  _abort_interrupted(repo)
  if res.pre_sha:
    if not _restore_candidate(
      repo, _local_branch(repo), res.new_sha or "", res.pre_sha,
    ):
      return replace(
        res,
        status="error",
        error=(
          "rollback_ref_changed: a newer writer owns the served branch"
          if _rev(repo, _local_branch(repo)) != res.pre_sha else
          "rollback_incomplete: checkout changed; recovery marker retained"
        ),
      )
  if previous_upstream_sha:
    _set_upstream(repo, previous_upstream_sha)
  else:
    _clear_upstream(repo)
  # Apply does not create/replace the restart marker until preparation succeeds.
  # A marker already present before this attempt belongs to earlier on-disk
  # backend changes and must survive this failed frontend candidate.
  CONFLICT_FLAG.unlink(missing_ok=True)
  message = f"frontend_build_failed: {error!r}"[:_ERROR_EXCERPT_CHARS]
  restore_error = _restore_update_dependencies(
    repo, frontend_changed=frontend_changed,
  )
  if restore_error:
    message += "\n" + restore_error
  _write_rolled_back_flag(res.target_sha, message)
  _clear_reconcile_pre()
  return replace(
    res,
    status="rolled_back",
    new_sha=res.pre_sha,
    error=message,
    hook_source_sha=previous_upstream_sha,
  )


@dataclass(frozen=True)
class _Carried:
  """Working edits carried through one update as a transient overlay commit.

  ``served`` is the committed tip the owner had (what ``git status`` read
  against); ``pre`` is the tip after carrying, equal to ``served`` when the
  tree was clean; ``working`` is the transient commit when there were edits.
  """

  served: str
  pre: str
  working: str | None


def _carry_working_edits(repo: Path, local: str) -> _Carried:
  served = _rev(repo, local)
  # Platform capture stages working bytes; a version already in the index
  # is a separate owner input, not permission to flatten it. Retain its exact
  # index/stages/flags and GC roots before commit_local touches that index.
  if _index_needs_preservation(repo, served):
    _preserve_checkout_state(repo, served, served)
  if _unmerged_paths(repo):
    # Platform capture is not the owner of another merge's resolution.
    # Preserve its stages but let native checkout refuse the unresolved index.
    return _Carried(served=served, pre=served, working=None)
  app_git.commit_local(repo, app_git.overlay_message(
    "platform: working edits carried across update",
    unit=app_git.OVERLAY_WORKING_UNIT, disposition="wip",
  ))
  pre = _rev(repo, local) or served
  return _Carried(served=served, pre=pre, working=pre if pre != served else None)


def _writes_into(tracked: set[str], checkout: str) -> bool:
  """Whether a tracked path is the nested checkout ``checkout`` (``dir/``),
  lies under it, or lies above it."""
  return any(path.startswith(checkout) or checkout.startswith(f"{path}/") for path in tracked if path)


def _nested_checkouts_in_the_way(repo: Path, target: str) -> list[str]:
  """Nested Git checkouts, ignored or not, with a commit or without, that a
  forced checkout of ``target`` would write into or remove. ``read-tree
  --reset`` deletes such a directory whole, its history and uncommitted
  files with it, and no snapshot holds those: a commit is only a gitlink."""
  tracked = set(_git("ls-tree", "-r", "--name-only", "-z", target, repo=repo).stdout.split("\0"))
  return [
    path for listing in (("--exclude-standard",), ("--ignored", "--exclude-standard"))
    for path in _git("ls-files", "--others", "-z", *listing, repo=repo).stdout.split("\0")
    if path.endswith("/") and _writes_into(tracked, path)
  ]


def _nested_checkouts_under(worktree: Path) -> list[str]:
  """Every Git checkout inside ``worktree`` but its own, ignored or not, with
  a commit or without: a directory holding a ``.git``. Removing ``worktree``
  whole would delete each, its history and uncommitted files with it, and no
  snapshot of ``worktree`` holds those (a commit is only a gitlink)."""
  found = []
  for top, dirs, files in os.walk(worktree):
    here = Path(top)
    if here != worktree and (".git" in dirs or ".git" in files):
      found.append(f"{here.relative_to(worktree).as_posix()}/")
      dirs.clear()
    else:
      dirs[:] = [name for name in dirs if name != ".git"]
  return sorted(found)


def _remove_resolver_copy(repo: Path, worktree: Path) -> bool:
  """Remove the resolver's copy (the update candidate worktree) whole, only
  while no Git checkout is inside it (``_nested_checkouts_under``). With one,
  nothing is removed and this returns False: the copy stays where it is."""
  if worktree.is_dir() and (nested := _nested_checkouts_under(worktree)):
    log.warning("platform: kept %s whole; it holds Git checkouts: %s", worktree, ", ".join(nested))
    return False
  app_git.remove_overlay_worktree(repo, worktree)
  _kept_marker(worktree).unlink(missing_ok=True)
  return True


def _working_tree_oid(repo: Path, base: str, *, force_paths: list[str] | None = None) -> str:
  """Snapshot tracked and unignored files without changing the shared index."""
  with tempfile.TemporaryDirectory(prefix="mobius-platform-index-") as tmp:
    index = Path(tmp) / "index"
    app_git._run_with_index(repo, index, "-c", "core.sparseCheckout=false", "read-tree", base)
    app_git._run_with_index(repo, index, "-c", "core.sparseCheckout=false", "add", "-A", ".")
    if force_paths:
      app_git._run_with_index(
        repo, index, "-c", "core.sparseCheckout=false", "add", "-f",
        "--pathspec-from-file=-", "--pathspec-file-nul", input="\0".join(force_paths) + "\0",
      )
    return app_git._run_with_index(repo, index, "write-tree").stdout.strip()


def _reconcile_pass(
  repo: Path,
  *,
  target_ref: str,
  fetch_remote: bool,
  deepen: bool,
  progress: Callable[[PlatformUpdatePhase], None] | None,
) -> ReconcileResult:
  """One reconcile pass; see :func:`reconcile_clone` for the contract."""
  if not (repo / ".git").exists():
    return ReconcileResult.unchanged("skipped", None, error="no_git")

  local = _local_branch(repo)
  # Abort before capturing runnable source, but abort itself displaces index
  # stages and working bytes. Keep that interrupted transaction first.
  if _reconcile_in_progress(repo):
    _preserve_checkout_state(repo, _rev(repo, "HEAD"), _rev(repo, local))
  _abort_interrupted(repo)
  pre = _rev(repo, local)

  if not _has_origin(repo):
    return ReconcileResult.unchanged("skipped", pre, error="no_origin")

  if fetch_remote:
    if progress:
      progress(PlatformUpdatePhase.FETCHING)
    fetched = _fetch(repo)
    if not fetched:
      # Offline is non-fatal: keep serving the current clone until the next explicit update.
      _write_offline_flag("fetch_failed")
      return ReconcileResult.unchanged("offline", pre, error="fetch_failed")
    OFFLINE_FLAG.unlink(missing_ok=True)

  target = _rev(repo, target_ref)
  if not target:
    _write_offline_flag("no_target_ref")
    return ReconcileResult.unchanged("offline", pre, error="no_target_ref")

  reconciliation = app_git.ReconciliationReceipt()

  # Already integrated: local main contains origin/main. Nothing to apply. Sync
  # the upstream marker and clear any stale conflict/rollback flag (this target
  # is fully in main, so a prior conflict/rollback for it is moot). The working
  # tree is untouched — any uncommitted local edits stay on disk.
  if _is_ancestor(repo, target, local):
    try:
      app_git.retire_landed_equivalent_changes(repo, target)
    except Exception:
      log.warning(
        "platform: could not retire contribution provenance",
        exc_info=True,
      )
    _set_upstream(repo, target)
    CONFLICT_FLAG.unlink(missing_ok=True)
    ROLLED_BACK_FLAG.unlink(missing_ok=True)
    return ReconcileResult.unchanged("up_to_date", pre, target)

  # A merge parked for a resolver owns the candidate worktree until it is
  # finished or abandoned. A boot or a repeated Apply must not replace it
  # underneath the resolver's edits; Settings still shows that newer
  # releases are stacked up behind the parked one.
  parked = _parked_overlay_for(repo, pre)
  if parked is not None:
    flag = _read_conflict_flag() or {}
    return ReconcileResult.unchanged(
      "conflict", pre, str(parked.get("target") or target),
      conflict_paths=list(flag.get("paths") or []),
      overlay=parked,
    )

  if progress:
    progress(PlatformUpdatePhase.RECONCILING)
  # A deploy advanced origin beyond committed main. Carry any uncommitted edits
  # as a transient overlay commit FIRST so neither activation nor the merge
  # can discard them; ``reconcile_clone`` unwinds it afterwards.
  _reattach_detached_head(repo, local)
  carried = _carry_working_edits(repo, local)
  pre = carried.pre
  if pre:
    _write_reconcile_pre(pre)

  # From here on the working tree is mutated. The served tree MUST end at either
  # the update or exactly PRE — never a half-applied state — so any UNEXPECTED
  # git failure fails closed: abort anything in progress and hard-reset to PRE.
  # (The conflict/rollback branches below return normally; only a real error
  # reaches the except.)
  try:
    # Do not unshallow a clean instance merely because it is many releases
    # behind. The normal fetch has already transferred the new first-parent
    # chain, so Git can prove the overwhelmingly common fast-forward directly.
    # Only a shallow clone whose ancestry is still ambiguous needs the expensive
    # full-history fallback before we choose between fast-forward and merge.
    # ``_pass_would_deepen`` answers this same question before the carry.
    fast_forward = bool(pre) and _is_ancestor(repo, pre, target)
    if deepen and _is_shallow(repo) and not fast_forward:
      if progress:
        progress(PlatformUpdatePhase.FETCHING)
      _fetch_unshallow(repo)
      if progress:
        progress(PlatformUpdatePhase.RECONCILING)
      fast_forward = bool(pre) and _is_ancestor(repo, pre, target)
    _git("checkout", "-q", local, repo=repo, check=False)
    overlay_summary: dict | None = None
    if fast_forward:
      # main is fully contained in target (every commit on main is in target), so
      # a fast-forward is PROVABLY loss-free. This is decided by ANCESTRY, never by
      # an `upstream` marker that could drift and let `reset --hard` silently
      # discard committed local edits.
      candidate = target
      reconciliation = app_git.describe_reconciliation(
        repo, pre, target, local=pre,
      )
    else:
      ordinary_base = _git(
        "merge-base", pre, target, repo=repo, check=False,
      ).stdout.strip()
      if ordinary_base:
        reconciliation = app_git.describe_reconciliation(
          repo, ordinary_base, target, local=pre,
        )
      # Main and target diverged: merge their final trees once, then place the
      # resulting local delta on the reviewed upstream target.
      outcome = _apply_overlay(
        repo, carried, target, ordinary_base, reconciliation,
      )
      if isinstance(outcome, ReconcileResult):
        return outcome
      reconciliation = outcome.reconciliation
      overlay_summary = outcome.overlay
      candidate = outcome.tip
    result = _finalize_update(
      repo, local, pre=pre, tip=candidate, target=target, release=target,
      progress=progress, reconciliation=reconciliation,
      overlay=overlay_summary,
    )
    if result.status == "updated":
      _pin_if_retired(repo, target, carried.served, reconciliation)
    return result
  except Exception as exc:  # unexpected git failure — never serve a half-tree
    _abort_interrupted(repo)
    # A rejected checkout may mean a newer working edit, not a corrupt tree.
    # Never turn a non-destructive refusal into a destructive cleanup. An
    # incomplete transition retains its marker for the boot recovery owner.
    # Nothing here is actionable by a resolver, and any earlier flag belonged
    # to an attempt this pass already superseded: leave the served tree at PRE
    # with no stale conflict/rollback state to mislead the next status read.
    _remove_resolver_copy(repo, _overlay_candidate_path(repo))
    CONFLICT_FLAG.unlink(missing_ok=True)
    ROLLED_BACK_FLAG.unlink(missing_ok=True)
    marked_pre, marked_tip = _read_reconcile_pre()
    if (marked_pre == pre and (marked_tip is None
        or _checkout_matches_transition_target(repo, pre, marked_tip))):
      _clear_reconcile_pre()
    return ReconcileResult.unchanged("error", pre, target, error=repr(exc))


def _roll_back_update(
  repo: Path, local: str, pre: str, tip: str, target: str,
  message: str, error: str,
) -> ReconcileResult:
  """Serve the previous source after a rejected candidate."""
  if not _restore_candidate(repo, local, tip, pre):
    return ReconcileResult.unchanged(
      "error", pre, target,
      error=(
        "rollback_ref_changed: a newer writer owns the served branch"
        if _rev(repo, local) != pre else
        "rollback_incomplete: checkout changed; recovery marker retained"
      ),
    )
  _write_rolled_back_flag(target, message)
  CONFLICT_FLAG.unlink(missing_ok=True)
  _clear_reconcile_pre()
  return ReconcileResult.unchanged("rolled_back", pre, target, error=error)


def _finalize_update(
  repo: Path,
  local: str,
  *,
  pre: str,
  tip: str,
  target: str,
  release: str | None,
  progress: Callable[[PlatformUpdatePhase], None] | None,
  reconciliation: app_git.ReconciliationReceipt,
  overlay: dict | None,
  keep_candidate: Callable[[], object] | None = None,
) -> ReconcileResult:
  """Move the served branch to a complete candidate and run every gate.

  ``target`` is the incoming commit the candidate was merged onto. ``release``
  is the official release the candidate installs, or None when late edits
  merge back onto a swapped-in update: ``target`` is then that update's local
  commit, the swap already recorded its release, and contribution provenance
  waits for the swap's confirmation (``_retire_swap``).

  ``keep_candidate`` runs just before the resolver candidate is removed, so a
  finish can set aside edits made there while its tests ran.

  The one path that turns a candidate — a fast-forward target, a net-tree
  merge, or a resolver-finished merge — into the
  served tree: the declared dependency installs, the import probe, provenance
  bookkeeping, the upstream marker, flags, and the frontend rebuild. Every
  caller gets every gate, so a resolver-finished merge can never land with
  fewer checks than owner Apply. A rejected candidate rolls back to ``pre``
  (restoring the previous declared dependency versions) exactly like any
  other failed update.
  """
  changed = _activation_paths_between(repo, pre, tip)
  frontend_changed = any(path in _FRONTEND_DEPENDENCY_INPUTS for path in changed)
  touched_frontend = any(path.startswith("frontend/") for path in changed)

  backend_probe = platform_activation.backend_import_probe_required(changed)
  if progress:
    progress(PlatformUpdatePhase.TESTING)
  local_report = _check_local_tests(
    repo, snapshot=pre, prepared=tip, target=target,
    requires_image=(platform_activation.ActivationLevel.IMAGE_REBUILD.value
                    in _owed_activation(
                      repo, pre, tip,
                      release=release or recorded_upstream_sha(repo),
                    )["required_actions"]),
  )

  # Before anything moves, so a failure to keep them changes nothing live.
  if keep_candidate:
    keep_candidate()
  if (overlay or {}).get("mode") == "net" and tip != pre:
    # The new linear commit replaces the old local commit chain. Keep the
    # latest replaced chain reachable for undo; main's reflog has older ones.
    _git("update-ref", _PRE_UPDATE_REF, pre, repo=repo)
  _activate_candidate(repo, local, pre, tip)
  _remove_resolver_copy(repo, _overlay_candidate_path(repo))

  # A text-clean merge can fail at import or the candidate startup smoke. Roll it
  # back before accepting the update. Skip the probe when no served backend
  # code changed: that tree is byte-identical to the already-running version.
  if backend_probe:
    if progress:
      progress(PlatformUpdatePhase.VALIDATING)
    ok, err = _import_probe(repo)
    if not ok:
      return _roll_back_update(
        repo, local, pre, tip, target, err, err,
      )
  rejection = _local_change_rejection(local_report)
  if rejection:
    return _roll_back_update(repo, local, pre, tip, target, rejection, rejection)

  previous_upstream_sha = _rev(repo, UPSTREAM_BRANCH) or None
  result = ReconcileResult(
    "updated", pre, tip, target, error=None,
    reconciliation=reconciliation,
    overlay=overlay, local_tests=local_report,
  )
  if touched_frontend:
    # Source moved without a watcher event. Dropping the build stamp makes the
    # watcher's startup check (and /api/version's freshness fact) see the
    # served bundle as behind the source until a rebuild actually publishes.
    _invalidate_frontend_build_stamp(repo)
    if progress:
      progress(PlatformUpdatePhase.BUILDING)
    try:
      if frontend_changed:
        deps_ok, deps_err = _sync_frontend_dependencies(repo)
        if not deps_ok:
          raise RuntimeError(f"frontend dependency install failed: {deps_err}")
      _rebuild_frontend(repo, result)
    except Exception as exc:
      log.warning(
        "frontend build rejected platform update %s: %r", _short(target), exc,
      )
      return _roll_back_failed_frontend_build(
        repo, result, previous_upstream_sha, exc,
        frontend_changed=frontend_changed,
      )
  # Commit completion only after every rollback-capable gate has passed.
  # Until then the recovery marker still owns the ref/index/worktree transition;
  # provenance and the upstream marker must describe the previous generation.
  try:
    app_git.carry_equivalent_change_sources(repo, pre, tip)
    if release:
      app_git.retire_landed_equivalent_changes(repo, release)
  except Exception:
    # The target is already committed and validated.  A stale provenance ref is
    # harmless and can be retired by the next update; never turn housekeeping
    # into a false failed-update report after source has moved.
    log.warning("platform: could not update contribution provenance", exc_info=True)
  if release:
    _set_upstream(repo, release)
  CONFLICT_FLAG.unlink(missing_ok=True)
  ROLLED_BACK_FLAG.unlink(missing_ok=True)
  _clear_reconcile_pre()
  return result


def _invalidate_frontend_build_stamp(repo: Path) -> None:
  (repo / "frontend" / ".source-build-signature").unlink(missing_ok=True)


def reconcile_clone(
  repo: Path = PLATFORM_REPO,
  *,
  target_ref: str = DEFAULT_TARGET_REF,
  fetch_remote: bool = True,
  deepen: bool = True,
  progress: Callable[[PlatformUpdatePhase], None] | None = None,
) -> ReconcileResult:
  """Reconcile the served clone onto ``target_ref``, safely.

  Explicit updates only; startup never calls this source-changing path.
  Owner Apply passes a full reviewed oid with ``fetch_remote=False`` so it does
  not repeat network work or change the selected release, and
  ``deepen=False``: it deepened a shallow clone before its final validation
  (``_deepen_before_reviewed_pass``), so the pass fetches nothing after the
  plan was validated. A success that
  changes backend code still needs a restart. Never raises for an operational
  failure (offline, conflict, import-broken) — it returns a
  :class:`ReconcileResult` describing the outcome and normally leaves
  the update or pre-reconcile source with local edits preserved. An interrupted
  checkout that cannot be proved coherent retains its marker for boot recovery;
  it must not be imported as a settled source.
  """
  result = _reconcile_pass(
    repo, target_ref=target_ref, fetch_remote=fetch_remote, deepen=deepen,
    progress=progress,
  )
  if result.status == "skipped":
    return result
  local = _local_branch(repo)
  if _restore_working_edits(repo, local) and result.status == "updated":
    result = replace(result, new_sha=_rev(repo, local) or result.new_sha)
  return result


@dataclass(frozen=True)
class _Candidate:
  """A complete candidate tip for :func:`_finalize_update` to activate."""

  tip: str
  reconciliation: app_git.ReconciliationReceipt
  overlay: dict


def _final_tree_merge(repo: Path, source: str, target: str) -> app_git.MergeResult:
  """The one merge an update performs: the final local tree against a release.

  Reviewed contribution provenance may supply a newer shared base that removes
  duplicate-change conflicts; otherwise it is Git's ordinary three-way merge.
  A local draft of a contribution the release merged in revised form is set
  aside first, so the merged version arrives instead of a draft-vs-final
  conflict. Likewise an unchanged local copy of a pull request the release
  merged is retired (``app_git.set_aside_merged_work``). Review, Apply
  and the agent handoff all call this, so the conflict Review predicts is the
  conflict Apply would park. It writes Git objects only; no ref, index or
  working tree moves. ``local_oid`` names the local commit actually merged.
  """
  local, retired = app_git.set_aside_merged_work(repo, source, target)
  merged = (
    app_git.merge_with_equivalent_changes(repo, local, target)
    or app_git.merge_refs(repo, local, target)
  )
  return replace(
    merged, local_oid=local,
    reconciliation=(
      replace(merged.reconciliation, retired_paths=retired) if retired
      else merged.reconciliation
    ),
  )


def _apply_overlay(
  repo: Path,
  carried: _Carried,
  target: str,
  ordinary_base: str,
  reconciliation: app_git.ReconciliationReceipt,
) -> ReconcileResult | _Candidate:
  """Reconcile the final local and upstream trees once, off the served tree.

  Historical local commits may contain older versions of changes that have
  since landed upstream. Replaying each commit makes the owner resolve those
  obsolete intermediate states. A single three-way merge compares only the
  final trees, using reviewed contribution provenance when available.
  """
  source = carried.served
  merged = _final_tree_merge(repo, source, target)
  if merged.equivalent_change_refs:
    reconciliation = merged.reconciliation
  elif merged.reconciliation.retired_paths:
    reconciliation = replace(
      reconciliation, retired_paths=merged.reconciliation.retired_paths,
    )
  return _merged_candidate(
    repo, carried, target, merged,
    right=target, base=merged.merge_base_oid or ordinary_base,
    reconciliation=reconciliation,
  )


def _merged_candidate(
  repo: Path,
  carried: _Carried,
  target: str,
  merged: app_git.MergeResult,
  *,
  right: str,
  base: str,
  reconciliation: app_git.ReconciliationReceipt,
  resolved_working: tuple[str, str] | None = None,
  source: str | None = None,
) -> ReconcileResult | _Candidate:
  """Turn one final-tree merge into a candidate on ``target``, or park it.

  ``merged`` combines the committed local source with ``right`` (the reviewed
  target, or a resolver's answer on it) from ``base``; its result becomes the
  one local commit on ``target``. The transient working-tree commit is NOT
  part of that durable delta: uncommitted edits merge onto it separately so
  they return to the owner's working tree after activation.
  ``resolved_working`` is a resolver's answer to an earlier working-edit
  conflict as ``(answer commit, the working commit it was resolved from)``.
  If live edits changed under that answer, they are merged afresh instead.
  ``source`` names the commit whose units label the delta: the served tip,
  or saved changes being restored onto it.
  """
  if merged.status == "conflict":
    return _park_net_conflict(
      repo, carried, target, source=merged.local_oid or carried.served,
      right=right, base=base, stage="committed", reconciliation=reconciliation,
    )
  if not merged.merged_tree_oid:
    raise PlatformUpdateError("The local and upstream trees could not be merged.")
  tip = _net_overlay_commit(repo, target, merged.merged_tree_oid, source or carried.served)
  dirty = None
  if resolved_working is not None:
    answer, answered_from = resolved_working
    dirty = app_git.merge_refs(repo, carried.pre, answer, merge_base=answered_from)
    if dirty.status == "conflict":
      dirty = None
  if dirty is None and carried.working:
    dirty = app_git.merge_refs(repo, carried.pre, tip, merge_base=carried.served)
    if dirty.status == "conflict":
      return _park_net_conflict(
        repo, carried, target, source=carried.pre, right=tip,
        base=carried.served, stage="working", reconciliation=reconciliation,
      )
  if dirty is not None:
    if not dirty.merged_tree_oid:
      raise PlatformUpdateError("The working-tree merge returned no tree.")
    tip = _working_overlay_commit(repo, tip, dirty.merged_tree_oid)
  return _Candidate(tip, reconciliation, {"mode": "net", "source": carried.served})


# Updates that retired local copies keep the served commit they came from
# pinned, newest first, so the owner can recover them; older pins are dropped.
_RETIRED_PINS_KEPT = 3
_RETIRED_PIN_PREFIX = f"{_SET_ASIDE_PREFIX}/retired-"


def _pin_if_retired(
  repo: Path, target: str, served: str,
  reconciliation: app_git.ReconciliationReceipt,
) -> None:
  """Pin ``served`` once an update that retired local copies of it is kept:
  activated, prepared, or parked for a resolver. Best effort: the update
  already succeeded, and the copies stay in ``served``'s history."""
  if not reconciliation.retired_paths:
    return
  try:
    _pin_retired_local_copies(repo, target, served)
  except Exception:
    log.warning("platform: could not pin retired local copies", exc_info=True)


def _pin_retired_local_copies(repo: Path, target: str, served: str) -> str:
  """Pin ``served``, which still holds the copies an update to ``target``
  retired (status lists it under ``recovery_refs``), and drop the oldest
  ``retired-*`` pins beyond the newest few. The name starts with the time
  of retirement, so newest means most recently retired, whatever the commit
  dates. Other set-aside refs belong to rollback and resolver recovery and
  are never touched here."""
  stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
  ref = f"{_RETIRED_PIN_PREFIX}{stamp}-{target[:8]}"
  _git("update-ref", ref, served, repo=repo)
  pins = _git(
    "for-each-ref", "--sort=-refname", "--format=%(refname)",
    f"{_RETIRED_PIN_PREFIX}*", repo=repo,
  ).stdout.split()
  for stale in [pin for pin in pins if pin != ref][_RETIRED_PINS_KEPT - 1:]:
    _git("update-ref", "-d", stale, repo=repo, check=False)
  return ref


def _park_net_conflict(
  repo: Path, carried: _Carried, target: str,
  *, source: str, right: str, base: str, stage: str,
  reconciliation: app_git.ReconciliationReceipt,
) -> ReconcileResult:
  """Park all residual conflicts from one tree merge in an isolated worktree.

  ``stage`` is ``committed`` when the committed source conflicts, or
  ``working`` when only the uncommitted edits conflict with a clean committed
  candidate (``right``); a resolved working answer stays uncommitted. A
  committed ``source`` other than ``served`` is the commit that retired merged
  local copies; the resolver starts there (``left``).
  """
  worktree = _overlay_candidate_path(repo)
  if not _remove_resolver_copy(repo, worktree):
    raise PlatformUpdateError("resolver_nested_checkout")
  _git("worktree", "add", "--detach", "-q", str(worktree), source, repo=repo)
  paths = app_git.start_conflict_merge(
    worktree, merge_base=base, local_branch="HEAD", upstream_branch=right,
  )
  if not paths:
    raise PlatformUpdateError(
      "The net merge verdict changed while preparing its conflict worktree."
    )
  _git("update-ref", _CONFLICT_RIGHT_REF, right, repo=repo)
  parked = {
    "mode": "net", "worktree": str(worktree), "served": carried.served,
    "pre": carried.pre, "target": target, "paths": paths,
    "stage": stage, "base": base, "right": right, "parked_at": _parked_at(target),
    **_recorded_merge(repo, source, right, base),
    **_conflict_units(repo, carried.served, target, paths, reconciliation),
  }
  if stage == "committed" and source != carried.served:
    parked["left"] = source
  _write_conflict_flag(target, paths, overlay=parked)
  _pin_if_retired(repo, target, carried.served, reconciliation)
  ROLLED_BACK_FLAG.unlink(missing_ok=True)
  _clear_reconcile_pre()
  return ReconcileResult.unchanged(
    "conflict", carried.pre, target, conflict_paths=paths, overlay=parked,
    reconciliation=app_git.describe_reconciliation(
      repo, base, right, local=source, conflict_paths=paths,
    ),
  )


def _recorded_merge(
  repo: Path, left: str, right: str, base: str | None,
) -> dict:
  """What Git's own merge of the parked inputs gave, for the resolver.

  ``merged`` is the tree, markers included; ``merged_conflicts`` names every
  path Git reports as conflicted. The candidate marks only some of them: a
  rename plus an edit of a binary is marked under the old name while Git
  conflicts at the new one, with one side's bytes and no markers.

  The resolver lists what its staged answer changes beyond this tree rather
  than re-reading both sides' whole diffs: Git already merged the rest, so
  only the marked files, and anything the answer touched besides them, show.
  The tree is one no commit holds, so it is kept reachable like the parked
  incoming side.
  """
  try:
    merged = app_git.merge_refs(repo, left, right, merge_base=base)
  except RuntimeError:
    log.warning("platform: could not record Git's merge for the resolver", exc_info=True)
    return {"merged": None}
  tree = merged.merged_tree_oid or merged.conflict_tree_oid
  _git("update-ref", _CONFLICT_MERGED_REF, tree, repo=repo)
  return {"merged": tree, "merged_conflicts": merged.conflict_paths}


def _conflict_units(
  repo: Path, served: str, target: str, paths: list[str],
  reconciliation: app_git.ReconciliationReceipt,
) -> dict:
  """Which local unit owns each conflicted path, and what that unit intends.

  Older readers ignore these keys; the resolver message groups by them.
  """
  try:
    units = app_git.overlay_units(repo, served, target)
  except Exception:
    log.warning("platform: could not label conflicts by unit", exc_info=True)
    return {}
  wanted = set(paths)
  owned = {path: unit for unit in units for path in unit.paths if path in wanted}
  retired_prs = sorted({item.pr for item in reconciliation.retired_paths})
  return {
    "units": {path: unit.slug for path, unit in sorted(owned.items())},
    "unit_intent": {
      unit.slug: {
        "subject": unit.subject, "disposition": unit.disposition,
        "pr": unit.pr, "commits": list(unit.commits[-5:]),
      }
      for unit in owned.values()
    },
    "retired_prs": retired_prs,
  }


def _park_for_repair(
  repo: Path, target: str, image_digest: str | None,
) -> None:
  """Open the reviewed release in the isolated candidate for an agent.

  The agent works on this frozen copy of the merged update instead of the
  live checkout. Finishing goes through ``finish_platform_overlay_update``
  (``POST /api/platform/overlay-finish``), which the backend owns; it merges
  any live edits made meanwhile in one short locked step just before the
  switch.
  """
  source = _rev(repo, _local_branch(repo))
  carried = _Carried(served=source, pre=source, working=None)
  merged = _final_tree_merge(repo, source, target)
  base = merged.merge_base_oid or _git(
    "merge-base", source, target, repo=repo, check=False,
  ).stdout.strip()
  if merged.status == "conflict":
    _park_net_conflict(
      repo, carried, target, source=merged.local_oid, right=target,
      base=base, stage="committed", reconciliation=merged.reconciliation,
    )
    flag = _read_conflict_flag() or {}
    parked = {
      **(flag.get("overlay") or {}), "image_digest": image_digest,
    }
    _write_conflict_flag(target, list(flag.get("paths") or []), overlay=parked)
    return
  left = merged.local_oid
  worktree = _overlay_candidate_path(repo)
  if not _remove_resolver_copy(repo, worktree):
    raise PlatformUpdateError("resolver_nested_checkout")
  _git("worktree", "add", "--detach", "-q", str(worktree), left, repo=repo)
  # Leave the clean merge open so the agent's staged answer is picked up by
  # the same continue step a conflict resolution uses.
  app_git._run(worktree, "merge", "--no-commit", "--no-ff", "-q", target, check=False)
  _git("update-ref", _CONFLICT_RIGHT_REF, target, repo=repo)
  paths = _unmerged_paths(worktree)
  parked = {
    "mode": "net", "worktree": str(worktree), "served": source, "pre": source,
    "target": target, "paths": paths, "stage": "committed", "base": base,
    # The candidate ran Git's ordinary merge above, so its own merge base.
    "right": target, **_recorded_merge(repo, left, target, None),
    "image_digest": image_digest, "parked_at": _parked_at(target),
    **({"left": left} if left != source else {}),
  }
  _write_conflict_flag(target, paths, overlay=parked)
  _pin_if_retired(repo, target, source, merged.reconciliation)


class PreparedUpdate(TypedDict):
  """A checked update waiting to be swapped in, or swapped in and settling."""

  state: Literal["prepared", "swapped", "reverted"]
  snapshot: str  # the live source the update was prepared from
  prepared: str  # the checked commit that boots
  target: str  # the reviewed release it contains
  image_digest: str | None
  requires_image: bool
  local_tests: dict | None  # best-effort evidence, not complete local coverage
  late: str | None  # live state saved at the swap, in-progress edits on top
  late_committed: str | None  # its committed part
  # The late edits merged back into the live checkout; the record stays
  # swapped until a server serves them, so a merged tree that cannot start is
  # still returned to ``late`` by the boot transaction.
  replayed: str | None
  # The boot already serving when ``replayed`` merged back (None when it
  # merged before the server imported). That boot never loaded it, even when
  # the commit is the one it serves (the edits came back uncommitted).
  replayed_boot: str | None
  # The container replacement whose success confirms an image-requiring
  # update: ``{"controller": "railway" | "host", "id": ...}``. Only that exact
  # operation retires the record (``reconcile_bound_operation``). None means
  # the started server confirms it: a restart-only update, or one whose image
  # was already running.
  operation: dict | None
  # ``BOOT_PROTOCOL`` of the code that wrote the record (0 before it existed).
  protocol: int
  # Bookkeeping the swap replaced, restored exactly if the swap is reverted:
  # ``{"upstream": sha | None, "activation": marker text | None}``.
  restore: dict | None
  # The tree the boot itself established, so a revert sets aside only work
  # made after it: what the boot's merge-back left (in-progress edits
  # included), or the update alone when a resolver merged the late edits
  # back later; that answer is resolver work, not boot state.
  booted_tree: str | None


def read_prepared_update() -> PreparedUpdate | None:
  try:
    record = json.loads(PREPARED_UPDATE_PATH.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return None
  if not isinstance(record, dict) or record.get("state") not in {
    "prepared", "swapped", "reverted",
  }:
    return None
  return PreparedUpdate(
    state=record["state"],
    snapshot=str(record.get("snapshot") or ""),
    prepared=str(record.get("prepared") or ""),
    target=str(record.get("target") or ""),
    image_digest=record.get("image_digest") or None,
    requires_image=bool(record.get("requires_image")),
    local_tests=record.get("local_tests"),
    late=record.get("late") or None,
    late_committed=record.get("late_committed") or None,
    replayed=record.get("replayed") or None,
    replayed_boot=record.get("replayed_boot"),
    operation=_valid_operation(record.get("operation")),
    protocol=record.get("protocol") if isinstance(record.get("protocol"), int) else 0,
    restore=record.get("restore") if isinstance(record.get("restore"), dict) else None,
    booted_tree=record.get("booted_tree") or None,
  )


def _valid_operation(value: object) -> dict | None:
  if not isinstance(value, dict):
    return None
  controller, ident = value.get("controller"), value.get("id")
  if controller not in {"railway", "host"} or not isinstance(ident, str):
    return None
  if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", ident):
    return None
  return {"controller": controller, "id": ident}


def _write_prepared_update(record: PreparedUpdate) -> None:
  _atomic_write_text(PREPARED_UPDATE_PATH, json.dumps(record, sort_keys=True))


def _clear_prepared_update(repo: Path) -> None:
  PREPARED_UPDATE_PATH.unlink(missing_ok=True)
  for ref in (_PREPARED_REF, _LATE_REF):
    _git("update-ref", "-d", ref, repo=repo, check=False)


def _check_local_tests(
  repo: Path, *, snapshot: str, prepared: str, target: str,
  requires_image: bool = False,
) -> dict:
  """Own the same frozen comparison for prepared and legacy updates.

  Neither test run may dirty the served checkout or the validated candidate.
  Worktrees share installed dependencies, not working files or runtime data.
  Another image's tests must not be judged against this image's dependencies.
  """
  # Static and image-independent, so it runs first: when it already rejects
  # the candidate, running the tests could not change that verdict.
  started = time.monotonic()
  # One budget for both sides: the baseline reserves the candidate's share.
  deadline = started + local_change_tests.TIMEOUT_SECONDS
  removed = removed_references.find(repo, target, prepared, snapshot)
  selection = local_change_tests.select(repo, target, prepared, snapshot)
  tests = selection.tests
  unavailable = (
    "local changes use names this release removed" if removed
    else "target image test runtime is not available before activation" if requires_image
    else "no local tests selected for the changed files" if not tests else None
  )
  timing = ""
  if unavailable:
    result = local_change_tests.LocalTestRun(unavailable=unavailable)
    runs = [result, result]
  else:
    sides: dict[str, dict[str, local_change_tests.LocalTestRun]] = {}
    with tempfile.TemporaryDirectory(prefix="mobius-update-tests-") as tmp:
      for label, revision in (("baseline", snapshot), ("candidate", prepared)):
        checkout = Path(tmp) / label
        try:
          _git("worktree", "add", "--detach", "-q", str(checkout), revision, repo=repo)
          baseline = sides.get("baseline")
          sides[label] = local_change_tests.run_suites(
            checkout, tests, deadline=deadline, reserve=baseline is None,
            # A file that passed nothing before cannot show a regression; key
            # the rerun by passing file so the candidate reruns it wherever it
            # now groups it, not by the baseline suite name it may have left.
            only=None if baseline is None else local_change_tests.rerun_keys(baseline),
          )
        finally:
          app_git.remove_overlay_worktree(repo, checkout)
    runs = [local_change_tests.combine(list(sides[label].values())) for label in ("baseline", "candidate")]
    timing = "; ".join(f"{label}: {local_change_tests.describe_timing(sides[label])}" for label in sides)
  report = {
    **local_change_tests.compare(tests, *runs, omitted=selection.omitted),
    "removed_references": removed,
    "baseline_sha": snapshot, "candidate_sha": prepared, "target_sha": target,
  }
  log.info(
    "platform update local tests for %s: %s, %d selected file(s), "
    "%d regression(s), %.1fs%s%s",
    target[:12], report["status"], len(tests), len(report["regressions"]),
    time.monotonic() - started,
    f"; incomplete: {'; '.join(report['incomplete'])}" if report["incomplete"] else "",
    f"; timing: {timing}" if timing else "",
  )
  return report


def _local_change_rejection(report: dict) -> str | None:
  """Why the owner's local changes cannot run on this candidate, if they cannot."""
  if report["removed_references"]:
    return removed_references.describe(report["removed_references"])
  if report["regressions"]:
    return local_change_tests.describe(report["regressions"])
  return None


def _prepare(
  repo: Path, *, snapshot: str, prepared: str, target: str,
  image_digest: str | None, checkout: Path,
  progress: Callable[[PlatformUpdatePhase], None] | None = None,
) -> PreparedUpdate:
  """Check a finished update on its frozen copy and record it for the swap.

  ``checkout`` holds exactly ``prepared``. Nothing here touches the live
  checkout: it keeps serving ``snapshot`` plus any later edits until the next
  shutdown swaps the update in. A caller passing ``progress`` owns the
  operation's progress record, including its terminal phase.
  """
  from app.restart_util import RestartSourceInvalid, validate_restart_source

  if (
    _changes_python_dependencies(repo, snapshot, prepared)
    and not image_activates_updates()
  ):
    # Only an image whose own boot swaps in, probes, and can revert the update
    # may prepare source that imports packages this image does not have.
    raise PlatformUpdateError("image_rebuild_required")
  # The image is owed for this release's changes and for any activation the
  # running image still owes (a Finish after the source already contains the
  # release has no incoming changes but still needs its image).
  impact = _owed_activation(repo, snapshot, prepared, release=target)
  requires_image = (
    platform_activation.ActivationLevel.IMAGE_REBUILD.value
    in impact["required_actions"]
  )
  # This image's import verdict decides source it will run. Source for
  # another image is judged by that image's own boot probe, which reverts it.
  if not (requires_image and image_activates_updates()):
    if progress:
      progress(PlatformUpdatePhase.VALIDATING)
    try:
      validate_restart_source(checkout)
    except RestartSourceInvalid as exc:
      raise PlatformUpdateError(str(exc)) from exc
  if progress:
    progress(PlatformUpdatePhase.TESTING)
  local_report = _check_local_tests(
    repo, snapshot=snapshot, prepared=prepared, target=target,
    requires_image=requires_image,
  )
  rejection = _local_change_rejection(local_report)
  if rejection:
    raise PlatformUpdateError(rejection)
  _git("update-ref", _PREPARED_REF, prepared, repo=repo)
  record = PreparedUpdate(
    state="prepared", snapshot=snapshot, prepared=prepared, target=target,
    image_digest=image_digest, requires_image=requires_image, late=None,
    local_tests=local_report,
    late_committed=None, replayed=None, replayed_boot=None, operation=None,
    protocol=BOOT_PROTOCOL, restore=None, booted_tree=None,
  )
  _write_prepared_update(record)
  if progress is None:
    _set_update_progress(
      PlatformUpdatePhase.COMPLETE, plan_id=None, target_sha=target,
      image_digest=image_digest, active=False,
    )
  return record


def _prepare_committed(
  repo: Path, *, snapshot: str, prepared: str, target: str,
  image_digest: str | None,
  progress: Callable[[PlatformUpdatePhase], None] | None = None,
) -> PreparedUpdate:
  """``_prepare`` the committed ``prepared`` in a temporary worktree."""
  with tempfile.TemporaryDirectory(prefix="mobius-prepared-") as tmp:
    checkout = Path(tmp) / "platform"
    _git("worktree", "add", "--detach", "-q", str(checkout), prepared, repo=repo)
    try:
      return _prepare(
        repo, snapshot=snapshot, prepared=prepared, target=target,
        image_digest=image_digest, checkout=checkout, progress=progress,
      )
    finally:
      app_git.remove_overlay_worktree(repo, checkout)


def prepare_reviewed_update(
  *,
  plan_id: str,
  current_sha: str,
  target_sha: str,
  image_digest: str | None = None,
  repo: Path = PLATFORM_REPO,
) -> PreparedUpdate | ReconcileResult:
  """Prepare a reviewed update from a snapshot of the live source.

  The merge runs against the committed snapshot only; edits made afterwards
  are late edits that boot merges back. A conflict parks for the resolver.
  """
  with _reconcile_flock():
    _validate_update_plan(
      repo, plan_id=plan_id, current_sha=current_sha,
      target_sha=target_sha, image_digest=image_digest,
    )
    carried = _Carried(served=current_sha, pre=current_sha, working=None)
    merged = _final_tree_merge(repo, current_sha, target_sha)
    base = merged.merge_base_oid or _git(
      "merge-base", current_sha, target_sha, repo=repo, check=False,
    ).stdout.strip()
    outcome = _merged_candidate(
      repo, carried, target_sha, merged, right=target_sha, base=base,
      reconciliation=merged.reconciliation,
    )
    if isinstance(outcome, ReconcileResult):
      flag = _read_conflict_flag() or {}
      overlay = {**(flag.get("overlay") or {}), "image_digest": image_digest}
      _write_conflict_flag(target_sha, list(flag.get("paths") or []), overlay=overlay)
      return outcome
    record = _prepare_committed(
      repo, snapshot=current_sha, prepared=outcome.tip, target=target_sha,
      image_digest=image_digest,
    )
    _pin_if_retired(repo, target_sha, current_sha, outcome.reconciliation)
    return record


async def prepare_platform_update(
  *,
  plan_id: str,
  current_sha: str,
  target_sha: str,
  image_digest: str | None = None,
) -> PreparedUpdate | PlatformApplyResult:
  """Prepare a reviewed update off the event loop.

  Returns the prepared record, or the conflict the review sheet renders (the
  merge is parked for its resolver and nothing was prepared).
  """
  outcome = await asyncio.to_thread(
    prepare_reviewed_update, plan_id=plan_id, current_sha=current_sha,
    target_sha=target_sha, image_digest=image_digest,
  )
  if not isinstance(outcome, ReconcileResult):
    return outcome
  return PlatformApplyResult(
    state=PlatformUpdateState.CONFLICT.value, needs_restart=False,
    activation=platform_activation.classify_activation([]),
    upstream_commit=target_sha, merge_commit=None,
    conflict_paths=outcome.conflict_paths, chat_id=None,
    phase=PlatformUpdatePhase.BLOCKED.value,
    reconciliation=outcome.reconciliation.as_dict(), error=None,
  )


class BootTransactionError(PlatformUpdateError):
  """The boot transaction could not establish a state this image may serve."""


def _swap_in(repo: Path, record: PreparedUpdate) -> PreparedUpdate:
  """Point the live checkout at a prepared update; the caller holds the lock.

  Everything live (commits and in-progress edits) is saved as one commit
  under ``_LATE_REF`` first. The record is written ``swapped`` before the
  branch moves, so a process that dies in between leaves a record the boot
  transaction finishes (``_settle_swap``). A failure raises with the live
  source and the prepared record restored.
  """
  local = _local_branch(repo)
  _reattach_detached_head(repo, local)
  restore = {
    "upstream": recorded_upstream_sha(repo),
    "activation": (
      RESTART_NEEDED_FLAG.read_text(encoding="utf-8")
      if RESTART_NEEDED_FLAG.exists() else None
    ),
  }
  carried = _carry_working_edits(repo, local)
  late = carried.pre
  swapped = PreparedUpdate(**{
    **record, "state": "swapped", "late": late,
    "late_committed": carried.served, "replayed": None, "replayed_boot": None,
    "restore": restore, "booted_tree": None,
  })
  try:
    _git("update-ref", _LATE_REF, late, repo=repo)
    _write_prepared_update(swapped)
    _activate_candidate(repo, local, late, record["prepared"])
  except Exception:
    _write_prepared_update(record)
    _restore_working_edits(repo, local)
    raise
  _clear_reconcile_pre()
  _finish_swap(repo, swapped)
  return swapped


def _finish_swap(repo: Path, record: PreparedUpdate) -> None:
  """Bookkeeping after the checkout reached the prepared update. Idempotent:
  the boot transaction repeats it after a crash between the two. A revert
  restores what it replaces (``record["restore"]``); contribution provenance
  moves only once the swap is confirmed (``_retire_swap``)."""
  # The update's one linear commit replaces the local commit chain, as in
  # Apply: keep the replaced chain (late commits included) reachable for undo.
  _git("update-ref", _PRE_UPDATE_REF, record["late_committed"], repo=repo)
  _set_upstream(repo, record["target"])
  ROLLED_BACK_FLAG.unlink(missing_ok=True)
  _record_update_activation(repo, record["prepared"], record["target"])


def restart_swaps_prepared_update() -> bool:
  """Whether the next restart installs a prepared update: one that needs no new
  image is swapped in at shutdown (``swap_in_prepared_update``), and one whose
  image is already running by that image's boot
  (``settle_prepared_update_for_this_image``)."""
  record = read_prepared_update()
  return bool(
    record is not None and record["state"] == "prepared"
    and (not record["requires_image"] or frozen_image_sha() == record["target"])
  )


def swap_in_prepared_update(
  *, cutover: bool, repo: Path = PLATFORM_REPO,
) -> bool:
  """At shutdown, after every chat is paused, swap in a prepared update that
  this image can run: a restart-only update.

  An update that needs a new image is swapped in by that image's own boot
  (``settle_prepared_update_for_this_image``), never by the outgoing
  container. Only an image without that boot transaction still swaps it at
  its container cutover. Returns whether the swap happened; failures leave the
  live source intact.
  """
  def swappable(record: PreparedUpdate | None) -> bool:
    return (
      record is not None and record["state"] == "prepared"
      and (
        not record["requires_image"]
        or (cutover and not image_activates_updates())
      )
    )

  # Check once without the lock so an ordinary restart never waits on it, then
  # again under it: the owner may cancel the update in between.
  if not swappable(read_prepared_update()):
    return False
  with _reconcile_flock():
    record = read_prepared_update()
    if not swappable(record):
      return False
    try:
      _swap_in(repo, record)
    except Exception:
      log.exception("platform: could not swap in the prepared update")
      return False
    return True


def _retire_swap(repo: Path, record: PreparedUpdate) -> None:
  """The swap is confirmed: move contribution provenance onto the update and
  drop the record, so nothing can return to the previous state any more."""
  try:
    app_git.carry_equivalent_change_sources(
      repo, record["late_committed"], record["prepared"],
    )
    app_git.retire_landed_equivalent_changes(repo, record["target"])
  except Exception:
    log.warning("platform: could not update contribution provenance", exc_info=True)
  _clear_prepared_update(repo)
  _archive_confirmed_update_resolver(repo, record["target"])


def _archive_confirmed_update_resolver(repo: Path, target: str) -> None:
  """Archive only after the exact update is confirmed; retain on DB failure.

  The caller holds the reconcile lock, which every binding writer also holds.
  """
  try:
    binding = json.loads(_completed_resolver_path(repo).read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return
  if binding.get("target") != target:
    return
  try:
    # A booted source is not finished while host/proxy/image activation remains.
    if _platform_activation_impact(repo, read_host=True)["required_actions"]:
      return
  except Exception:
    log.warning("platform: could not verify resolver activation", exc_info=True)
    return
  try:
    from app import chat_archive, models
    from app.database import SessionLocal
    with SessionLocal() as db:
      chat = db.get(models.Chat, binding.get("chat_id"))
      if chat is not None and chat.deleted_at is None and chat.created_by_app_id is None:
        chat_archive.archive_chat(db, chat)
  except Exception:
    log.warning("platform: confirmed update resolver could not be archived", exc_info=True)
    return
  _completed_resolver_path(repo).unlink(missing_ok=True)


def _archive_observed_update_resolver(repo: Path, target: str) -> None:
  """File the resolver from a status read, under the reconcile lock.

  Status is the only reader that sees host certification clear the last
  activation step, so no later completion path would file the chat. Without
  the lock, a reconcile could write the next resolver's binding between this
  read and the unlink, and the new binding would be lost. Never wait: while
  another reconcile holds the lock, a later status read files the chat.
  """
  if not _completed_resolver_path(repo).exists():
    return
  try:
    with _reconcile_flock(blocking=False):
      _archive_confirmed_update_resolver(repo, target)
  except PlatformUpdateError:
    pass  # A live reconcile holds the lock.
  except OSError:
    # Filing is best effort here; a status read must not fail because of it.
    log.warning("platform: resolver filing could not take the reconcile lock", exc_info=True)


def cancel_unfinished_update(repo: Path = PLATFORM_REPO) -> None:
  """Drop an update that has not been swapped in yet.

  Until the swap the live checkout is untouched, whether the update is parked
  for its resolver or prepared, so dropping it is always safe and is the
  owner's exit from a resolver that cannot finish. Once swapped, the update has
  booted and its late edits must merge back instead.
  """
  with _reconcile_flock():
    pending = unfinished_update(repo)
    if pending is None:
      return
    if not pending["cancellable"]:
      raise PlatformUpdateError("prepared_update_swapped")
    record = read_prepared_update()
    if record is not None and record["operation"] is not None:
      # Its replacement may still start; the controller releases it first.
      raise PlatformUpdateError("update_operation_bound")
    if CONFLICT_FLAG.exists():
      _drop_parked_resolution(repo)
    _clear_prepared_update(repo)
    _completed_resolver_path(repo).unlink(missing_ok=True)


def bind_update_operation(
  target_sha: str, operation: dict, repo: Path = PLATFORM_REPO,
  *, replacing: dict | None = None,
  require_followed_release: bool = False,
  image_digest: str | None = None,
  publish: Callable[[], None] | None = None,
) -> None:
  """Bind the container replacement that is to confirm a prepared update.

  Called before the replacement can start, so no other operation's success
  (an earlier attempt at the same release included) can retire the record.
  Compare-and-set: the record must be unbound, already bound to exactly this
  operation, or bound to ``replacing``, a binding the caller observed after
  the controller proved no replacement was running. A concurrent Finish that
  bound first therefore wins, and the other is refused before it publishes.

  This is the admission of a host replacement, one step under the reconcile
  lock that a Check also holds. ``require_followed_release`` admits only a
  record that is still the release this instance follows, and only as the one
  image that ``publish`` will send: ``image_digest`` (None on Main) must be the
  digest the record was prepared for and the digest the followed release proves
  now. A Check that withdrew or replaced the release before this lock was
  taken, or a preparation made again since the caller read its digest, refuses
  it, and no Check can run until ``publish`` (the request to the host) has been
  made. If ``publish`` fails, the record is left as it was.
  """
  bound = _valid_operation(operation)
  if bound is None:
    raise PlatformUpdateError("update_operation_invalid")
  with _reconcile_flock():
    record = read_prepared_update()
    if (
      record is None or record["state"] != "prepared"
      or record["target"] != target_sha or not record["requires_image"]
    ):
      raise PlatformUpdateError("update_plan_stale")
    if record["operation"] not in (None, bound, _valid_operation(replacing)):
      raise PlatformUpdateError("update_operation_bound")
    # A work branch checked out, or a Git lock left behind, since the update
    # was prepared would refuse this replacement's swap on every boot.
    wait_for_swappable_source(repo)
    if require_followed_release:
      channel = followed_channel()
      proven = release_image_digest(target_sha, repo)
      if (
        channel is None or not proven == record["image_digest"] == image_digest
        or (channel == platform_channel.STABLE and proven is None)
      ):
        raise PlatformUpdateError("update_plan_stale")
    _write_prepared_update(PreparedUpdate(**{**record, "operation": bound}))
    if publish is not None:
      try:
        publish()
      except BaseException:
        _write_prepared_update(record)
        raise


def late_edits_pending() -> bool:
  """Whether edits made on the previous source still await merge-back."""
  record = read_prepared_update()
  return (
    record is not None and record["state"] == "swapped"
    and not _serves_replayed(record)
  )


def _current_boot_id() -> str:
  """This server process's boot identity (``restart_ledger.current_boot_id``).

  Read directly: this module runs in the baked boot step, whose closure must
  not grow to include the restart ledger.
  """
  return os.environ.get("MOBIUS_BOOT_ID", "")


def _serves_replayed(record: PreparedUpdate, repo: Path = PLATFORM_REPO) -> bool:
  """Whether this server imported the merged-back late edits (or newer):
  it serves them and started after they merged back."""
  served = _served_platform_sha()
  return bool(record["replayed"] and served and (
    served == record["replayed"]
    or _is_ancestor(repo, record["replayed"], served)
  ) and record["replayed_boot"] != _current_boot_id())


def _swap_position(repo: Path, record: PreparedUpdate, head: str) -> str:
  """Where the checkout stands after a swap: the booted update awaiting its
  late edits (``pending``), those edits merged back (``replayed``), the saved
  previous state (``not_swapped``), or something else."""
  if record["replayed"]:
    if head == record["replayed"] or _is_ancestor(repo, record["replayed"], head):
      return "replayed"
  if head == record["prepared"]:
    return "pending"
  if not record["replayed"] and _is_ancestor(repo, record["prepared"], head):
    # Nothing but the merge-back moves the checkout between the swap and the
    # first started server, so a descendant of the update is its result even
    # if the process died before recording it.
    return "replayed"
  if head in {record["late"], record["late_committed"]}:
    return "not_swapped"
  return "unknown"


def _replay_parked(record: PreparedUpdate) -> bool:
  return record["state"] == "swapped" and bool(
    ((_read_conflict_flag() or {}).get("overlay") or {}).get("replay")
  )


def _replay_late_edits(
  repo: Path, record: PreparedUpdate, *, serving_boot: str | None = None,
) -> str:
  """Merge late edits onto the booted update, or park them; the caller holds
  the reconcile lock and has checked the checkout is exactly the update.
  ``serving_boot`` is the boot that already imported the update, if any."""
  local = _local_branch(repo)
  head = record["prepared"]
  # Late edits are local work and the booted update is the incoming
  # release: the same merge Apply uses, so in-progress edits come back
  # uncommitted and a conflict parks for a resolver on a frozen copy.
  late_committed = record["late_committed"] or record["late"]
  carried = _Carried(
    served=late_committed, pre=record["late"],
    working=record["late"] if record["late"] != late_committed else None,
  )
  outcome = _merged_candidate(
    repo, carried, head,
    app_git.merge_refs(repo, late_committed, head, merge_base=record["snapshot"]),
    right=head, base=record["snapshot"],
    reconciliation=app_git.ReconciliationReceipt(),
  )
  if isinstance(outcome, ReconcileResult):
    flag = _read_conflict_flag() or {}
    _write_conflict_flag(
      head, list(flag.get("paths") or []),
      overlay={**(flag.get("overlay") or {}), "replay": True, "live": head},
    )
    return "conflict"
  if outcome.tip != head:
    _activate_candidate(repo, local, head, outcome.tip)
    _clear_reconcile_pre()
    _restore_working_edits(repo, local)
  replayed = _rev(repo, local)
  _write_prepared_update(PreparedUpdate(**{
    **record, "replayed": replayed, "replayed_boot": serving_boot,
    "booted_tree": _working_tree_oid(repo, replayed),
  }))
  return "replayed"


# --- The boot transaction ---------------------------------------------------
#
# ``app.platform_boot`` runs these from the image's own baked checkout, before
# the entrypoint's guard and import probe, so the image that owns the Python
# packages decides whether served source may run on it. Served code never
# makes that decision for itself.


def settle_prepared_update_for_this_image(repo: Path = PLATFORM_REPO) -> str:
  """Boot, before anything imports the served tree: establish the source this
  image may run.

  An update that needs this exact image is swapped in now; one swapped in for
  another image is returned to its own saved previous state; an interrupted
  swap or merge-back is finished. Late edits merge back here, so the probe
  and the server both see the final tree. Activation bookkeeping and trusted
  hooks follow, and source needing a newer image's packages is refused.
  Returns the update's outcome (``none``, ``waiting``, ``replayed``,
  ``conflict`` or ``reverted``); raises ``BootTransactionError`` when no
  valid state can be established. Safe to repeat after a crash at any
  point.
  """
  image = frozen_image_sha()
  with _reconcile_flock():
    recovery = boot_guard_clean_served_tree(repo)
    _release_work_branch_hold()
    outcome = _settle_update_record(repo, image)
    if recovery == "boot_guard[reverted]" and outcome == "waiting":
      outcome = "reverted"
    _refuse_source_newer_than_image_packages(repo, image)
    _normalize_activation_marker()
    _complete_boot_activation(repo)
    hooks = _refresh_trusted_hooks(repo)
  log.info("platform boot: %s%s", recovery, f" hooks={hooks}" if hooks else "")
  return outcome


def _settle_update_record(repo: Path, image: str | None) -> str:
  record = read_prepared_update()
  if record is None:
    return "none"
  if record["protocol"] > BOOT_PROTOCOL:
    raise BootTransactionError(
      f"the update was prepared for boot protocol {record['protocol']}; "
      f"this image understands {BOOT_PROTOCOL}",
    )
  if record["state"] == "reverted":
    record = _settle_reverted(
      repo, record, set_aside=None, reason=_FAILED_STARTUP_CHECK,
    )
  if record["requires_image"] and image is None:
    raise BootTransactionError("this image does not record its own revision")
  on_image = not record["requires_image"] or image == record["target"]
  if record["state"] == "prepared":
    if record["requires_image"] and on_image:
      if _work_branch_holds_the_swap(repo, record):
        return "waiting"
      return activate_prepared_update_for_this_image(repo, record)
    return "waiting"
  if not on_image:
    _revert_swap(repo, record, reason=_REPLACEMENT_NOT_KEPT)
    return "reverted"
  return _settle_swap(repo, record)


class PackageShortfall(TypedDict):
  """One declared distribution this image does not install as declared.

  ``origin`` is the declaring input's (``PackageGap``); a gap may mix both.
  ``declared`` is None for a line naming no distribution (``-e``, a path or
  URL), whose ``name`` is then the line itself.
  """

  name: str
  declared: str | None
  installed: str | None
  kind: Literal["missing", "version", "unsupported"]
  origin: Literal["official_newer", "local"]


class PackageGap(TypedDict):
  """What the served source declares that this image does not install.

  ``origin`` is ``official_newer`` when an input comes from an official
  release newer than the image, otherwise ``local``. Only ``blocking`` gaps
  refuse a boot: a distribution an official-newer input declares and this
  image lacks entirely, or declares in a form this check cannot verify
  (``unmet_declaration``). A version-only gap, or one only a local input
  declares, is a warning (status ``restart_blocker``, which Settings shows
  as one naming each package); the import-level startup check stays the hard
  gate, and ``fix`` names what closes the gap (with the local ``commit`` to
  revert when a local input also falls short).
  """

  packages: list[PackageShortfall]
  inputs: list[str]
  origin: Literal["official_newer", "local"]
  declared_by: str | None
  fix: dict[str, str | None]
  blocking: bool


_REQUIREMENT_NAME = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?")
# Requirement-file options that bring in or constrain distributions; every
# other option (index, hash, binary policy) only changes how pip fetches.
_DEPENDENCY_OPTION = re.compile(r"-[erc]|--(?:editable|requirement|constraint)\b")
_ARCHIVE_SUFFIXES = (".whl", ".zip", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")


def marker_applies(marker: str, environment: dict[str, str]) -> bool | None:
  """Whether a declaration's environment ``marker`` holds in ``environment``,
  or None when it cannot be judged there: malformed, or naming a value
  ``environment`` does not establish (never filled in from this interpreter)."""
  try:
    parsed = Marker(marker)
  except InvalidMarker:
    return None
  names = set(re.findall(r"\w+", re.sub(r"'[^']*'|\"[^\"]*\"", "", str(parsed))))
  if not names - {"and", "or", "not", "in"} <= environment.keys():
    return None
  try:
    return parsed.evaluate(dict(environment))
  except (UndefinedComparison, UndefinedEnvironmentName):
    return None


def declared_python_packages(
  data: bytes, environment: dict[str, str] | None = None,
) -> dict[str, str | None]:
  """Package name (normalized) to version spec, for requirements or a lock.

  Only declarations whose environment marker holds in ``environment`` count
  (by default this interpreter's, which is the image's own): one excluded
  there declares nothing, so ``pkg==1; python_version < "3.12"`` beside
  ``pkg==2; python_version >= "3.12"`` gives the single applicable pin. Every
  applicable declaration of a name counts: repeated ones join into one spec
  (``pkg>=3`` and ``Pkg<4`` give ``>=3,<4``), so a later line cannot drop an
  earlier constraint. A line that declares a dependency this cannot name or
  judge (``-e``, ``-r``, ``-c``, a bare path, archive or URL, or a marker
  ``environment`` cannot decide) maps its own text to None, which
  ``unmet_declaration`` reports as ``unsupported``; only comments and pure
  options are ignored.

  ``scripts/request-container-upgrade.py`` keeps a copy, with
  ``marker_applies`` and ``unmet_declaration`` (it runs from fetched upstream
  on older installations and cannot import this module);
  ``test_request_container_upgrade`` pins that the copies agree.
  """
  environment = dict(default_environment()) if environment is None else environment
  packages: dict[str, str | None] = {}
  text = re.sub(r"\\\r?\n", " ", data.decode("utf-8", "replace"))
  for logical in text.splitlines():
    line = re.sub(r"(^|\s)#.*$", "", logical).strip()
    if not line or (line.startswith("-") and not _DEPENDENCY_OPTION.match(line)):
      continue
    match = None if line.startswith("-") else _REQUIREMENT_NAME.match(line)
    if (
      match is None or line[match.end():match.end() + 1] in {"/", "\\", ":", "+"}
      or match.group(1).lower().endswith(_ARCHIVE_SUFFIXES)
    ):
      packages[line] = None
      continue
    requirement, _, marker = line[match.end():].partition(";")
    # Options such as ``--hash`` follow the marker on a lock entry.
    marker = re.split(r"(?:^|\s)-", marker, maxsplit=1)[0].strip()
    applies = marker_applies(marker, environment) if marker else True
    if applies is None:
      packages[line] = None
      continue
    if not applies:
      continue
    spec = "".join(token for token in requirement.split() if not token.startswith("--"))
    name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
    packages[name] = ",".join(part for part in (packages.get(name), spec) if part)
  return packages


def unmet_declaration(
  spec: str | None, installed: str | None,
) -> Literal["missing", "version", "unsupported"] | None:
  """How ``installed`` falls short of the declared ``spec``, or None.

  ``spec`` is judged with PEP 440 semantics (ranges, ``~=``, wildcards), and
  an empty one accepts any version. A declaration this cannot judge, such as
  a URL or path reference (None from ``declared_python_packages``), is
  ``unsupported``: never assumed satisfied.
  """
  if spec is None:
    return "unsupported"
  if installed is None:
    return "missing"
  try:
    satisfied = SpecifierSet(spec).contains(Version(installed), prereleases=True)
  except (InvalidSpecifier, InvalidVersion):
    return "unsupported"
  return None if satisfied else "version"


def _installed_version(name: str) -> str | None:
  """This interpreter's installed version of ``name``: the image's truth,
  which a lock diff alone cannot show (for example a lost live install)."""
  try:
    return importlib.metadata.version(name)
  except importlib.metadata.PackageNotFoundError:
    return None


def _unmet_python_inputs(repo: Path, image: str | None) -> list[tuple[str, bytes, bool]]:
  """Package inputs this image does not install: ``(path, served, newer)``.

  Each input this image does not install (``image_installs_python_input``) is
  judged on its own:

  - declared somewhere in this image's own history: not newer than the image,
    so a newer image under older source (a container-only upgrade) is fine.
    The checkout need not hold the image's commit (an image seeds a shallow
    clone, and a container-only upgrade fetches nothing), so the image's
    build-recorded lineage (``image_lineage``) also proves the recorded
    release's own declarations are not newer;
  - declared in the official history (``app_git.official_history``) but never
    in the image's: a newer official release (``newer``);
  - declared in neither: a local package declaration.

  Official history is the proof, not the recorded release marker, which older
  updaters could set to a local commit. Without complete fetched official
  history (a shallow clone, or none fetched) the recorded release stands in
  for it, so an unproven input counts as newer rather than trusted.
  """
  baked = _build_info().get("image_inputs")
  if not isinstance(baked, dict) or not baked:
    return []
  # Absence from history proves nothing in a shallow clone (images seed one),
  # so only a complete clone may call an input local by its absence.
  official = [] if _is_shallow(repo) else app_git.official_history(repo)
  release = recorded_upstream_sha(repo)
  release_in_image = bool(release) and release in image_lineage()
  unmet = []
  for path in _PYTHON_DEPENDENCY_INPUTS:
    served = _served_bytes(repo, path)
    if served is None or image_installs_python_input(repo, path, served):
      continue
    if image and _declared_in_history(repo, image, path, served):
      continue
    if release_in_image and _git_blob(repo, release, path) == served:
      continue
    if official:
      newer = any(_declared_in_history(repo, tip, path, served) for tip in official)
    else:
      newer = bool(release) and _git_blob(repo, release, path) == served
    unmet.append((path, served, newer))
  return unmet


def python_package_gap(
  repo: Path = PLATFORM_REPO, image: str | None = None,
) -> PackageGap | None:
  """The packages this image lacks for the served source, or None.

  A live update record is settled before the boot transaction asks.
  """
  image = image or frozen_image_sha()
  unmet = _unmet_python_inputs(repo, image)
  if not unmet:
    return None
  newer = [(path, served) for path, served, is_newer in unmet if is_newer]
  local = [path for path, _served, is_newer in unmet if not is_newer]
  shortfalls: dict[str, PackageShortfall] = {}
  # Official-newer inputs first: a distribution both declare is the release's.
  for _path, served, is_newer in sorted(unmet, key=lambda item: not item[2]):
    for name, spec in declared_python_packages(served).items():
      installed = _installed_version(name) if spec is not None else None
      kind = unmet_declaration(spec, installed)
      if name in shortfalls or kind is None:
        continue
      shortfalls[name] = PackageShortfall(
        name=name, declared=spec, installed=installed, kind=kind,
        origin="official_newer" if is_newer else "local",
      )
  official = app_git.official_history(repo)
  excluded = ["--not", *official] if official else []
  local_commit = None
  if local:
    local_commit = _git(
      "log", "-1", "--format=%H", "HEAD", *excluded, "--", *local,
      repo=repo, check=False,
    ).stdout.strip() or None
  if newer:
    path, served = newer[0]
    declared_by = next((
      commit for tip in official or ["HEAD"]
      if (commit := _commit_declaring(repo, tip, path, served))
    ), None)
    release = _followed_release(repo).sha
    if not (release and all(_git_blob(repo, release, p) == b for p, b in newer)):
      release = declared_by
    fix: dict[str, str | None] = {"action": "replace_container", "target_sha": release}
    if local:
      fix["commit"] = local_commit
  else:
    declared_by = local_commit
    fix = {"action": "revert_local_declaration", "commit": declared_by}
  packages = sorted(shortfalls.values(), key=lambda item: item["name"])
  return PackageGap(
    packages=packages, inputs=[path for path, _served, _newer in unmet],
    origin="official_newer" if newer else "local", declared_by=declared_by,
    fix=fix,
    blocking=any(
      item["kind"] in {"missing", "unsupported"} and item["origin"] == "official_newer"
      for item in packages
    ),
  )


def describe_package_gap(gap: PackageGap) -> str:
  """Owner-facing sentences naming each package and what closes its part."""
  def shortfall(item: PackageShortfall) -> str:
    if item["declared"] is None:
      return f"{item['name']}: a declaration this check cannot verify"
    if item["kind"] == "unsupported":
      return f"{item['name']}: source declares {item['declared']}, which this check cannot verify"
    return f"{item['name']}: source declares {item['declared'] or 'it'}, this image " + (
      f"has {item['installed']}" if item["installed"] else "does not have it"
    )

  def detail(origin: str) -> str:
    listed = "; ".join(
      shortfall(item) for item in gap["packages"] if item["origin"] == origin
    )
    return f" ({listed})" if listed else ""

  fix = gap["fix"]
  sentences = []
  if gap["origin"] == "official_newer":
    target = (fix.get("target_sha") or "")[:12]
    release = f"release {target}" if target else "a release that includes them"
    sentences.append(
      "the platform source declares Python packages from a newer release than "
      f"this container image{detail('official_newer')}. Replace the container "
      f"with {release} (Settings, Finish update)."
    )
  local = detail("local")
  if gap["origin"] == "local" or local:
    commit = (fix.get("commit") or "")[:12]
    revert = f"Revert local commit {commit}" if commit else "Revert the uncommitted edit"
    sentences.append(
      f"{'A' if sentences else 'a'} local change declares Python packages this "
      f"container image does not install{local}. {revert} or wait for its release."
    )
  return " ".join(sentences)


# Key to the gap and, for a verdict the image's own check could not settle,
# when it expires (``time.monotonic``); a settled one keeps until the key moves.
_RESTART_BLOCKER_CACHE: dict[tuple, tuple[PackageGap | None, float | None]] = {}
# An image check that failed or timed out is retried this soon, so status
# does not keep the strict stand-in while restart admission's next attempt
# gets the image's answer.
_UNSETTLED_BLOCKER_SECONDS = 60
# One image check at a time: concurrent status polls on a stale cache wait
# for the first one's answer rather than each starting the subprocess.
_RESTART_BLOCKER_LOCK = threading.Lock()


def _installed_distributions_stamp() -> tuple:
  """Changes whenever a distribution is installed, upgraded or removed: each
  of those adds or removes a ``.dist-info`` entry in a site directory."""
  import site

  stamps = []
  for directory in (*site.getsitepackages(), site.getusersitepackages()):
    try:
      stamps.append((directory, os.stat(directory).st_mtime_ns))
    except OSError:
      stamps.append((directory, None))
  return tuple(stamps)


def restart_blocker(repo: Path = PLATFORM_REPO) -> PackageGap | None:
  """The package gap restart admission acts on: the same verdict
  (``restart_util.image_package_verdict``), with ``blocking`` as this image's
  boot decides it. Cached per image, served inputs, fetched release and
  installed distributions (so a live install that closes the gap shows at
  once), because the image's check and the history scan are too slow for
  every status poll. The image's check is bounded
  (``restart_util.PACKAGE_CHECK_TIMEOUT_SECONDS``) and runs once at a time;
  a verdict it could not settle is kept only ``_UNSETTLED_BLOCKER_SECONDS``."""
  from app.restart_util import image_boot_checks_packages, image_package_verdict

  inputs = tuple(
    hashlib.sha256(_served_bytes(repo, path) or b"").hexdigest()
    for path in _PYTHON_DEPENDENCY_INPUTS
  )
  key = (
    str(repo), frozen_image_sha(), image_boot_checks_packages(), inputs,
    *(_rev(repo, ref) for ref in app_git.OFFICIAL_HISTORY_REFS),
    recorded_upstream_sha(repo),
    # The gap names the followed release as its container target.
    _followed_release(repo).sha,
    _installed_distributions_stamp(),
  )
  with _RESTART_BLOCKER_LOCK:
    cached = _RESTART_BLOCKER_CACHE.get(key)
    if cached is None or (cached[1] is not None and time.monotonic() >= cached[1]):
      _allowed, gap, settled = image_package_verdict(repo)
      _RESTART_BLOCKER_CACHE.clear()
      cached = _RESTART_BLOCKER_CACHE[key] = (
        gap, None if settled else time.monotonic() + _UNSETTLED_BLOCKER_SECONDS,
      )
    return cached[0]


def _path_history(
  repo: Path, commit: str, path: str, data: bytes,
) -> tuple[str | None, list[tuple[str, str, str]]]:
  """``data``'s blob, and each change to ``path`` in ``commit``'s history as
  ``(commit, old blob, new blob)``, newest first and merge results included;
  ``(None, [])`` when git cannot say."""
  try:
    blob = subprocess.run(
      ["git", "-C", str(repo), "hash-object", "--stdin"],
      input=data, capture_output=True, check=True, timeout=_GIT_TIMEOUT,
      env=_scrubbed_git_env(repo),
    ).stdout.decode().strip()
    history = subprocess.run(
      ["git", "-C", str(repo), "log", "-m", "--format=commit %H", "--raw", "--no-abbrev",
       "--no-renames", commit, "--", path],
      capture_output=True, text=True, check=False, timeout=_GIT_TIMEOUT,
      env=_scrubbed_git_env(repo),
    )
  except (OSError, subprocess.SubprocessError):
    return None, []
  if history.returncode != 0:
    return None, []
  changes = []
  current = ""
  # Raw lines read ":<mode> <mode> <old blob> <new blob> <status>\t<path>".
  for line in history.stdout.splitlines():
    if line.startswith("commit "):
      current = line.split()[1]
    elif len(fields := line.split("\t", 1)[0].split()) >= 4:
      changes.append((current, fields[2], fields[3]))
  return blob, changes


def _commit_declaring(repo: Path, commit: str, path: str, data: bytes) -> str | None:
  """The newest commit in ``commit`` whose ``path`` became exactly ``data``."""
  blob, changes = _path_history(repo, commit, path, data)
  return next((sha for sha, _old, new in changes if new == blob), None)


def _declared_in_history(repo: Path, commit: str, path: str, data: bytes) -> bool:
  """Whether ``path`` held exactly ``data`` at some commit ``commit`` contains,
  merge results included."""
  blob, changes = _path_history(repo, commit, path, data)
  return any(blob in (old, new) for _sha, old, new in changes)


def _refuse_source_newer_than_image_packages(repo: Path, image: str | None) -> None:
  """Boot refuses only a blocking gap; a version-only one serves.

  The tradeoff: a refused ``activate`` makes the container exit ("refusing
  to start", ``backend/scripts/entrypoint.sh``), so refusing every version
  difference would leave an instance unable to start even to load a fix.
  The cost is that source may now serve on versions it did not declare (an
  image-only rollback, or a container-only upgrade to lower pins), and only
  the candidate import probe guards that mismatch."""
  gap = python_package_gap(repo, image)
  if gap and gap["blocking"]:
    raise BootTransactionError(describe_package_gap(gap))


def _refresh_trusted_hooks(repo: Path) -> str | None:
  """Install local Git hooks from the recorded upstream release only; returns
  None when nothing needed refreshing, ``refreshed``, or the error."""
  source = recorded_upstream_sha(repo)
  if source and not _is_ancestor(repo, source, "HEAD"):
    source = None  # Recovery may leave provenance unprovable; do not guess hook authority.
  error = _refresh_git_hooks(repo, source)
  if error == "":
    return "refreshed"
  return f"error:{error}" if error else None


# What the served source shows while a work branch holds an image update:
# written as the rollback receipt, which every release's Settings and
# scheduled runner already read.
_HELD_FOR_WORK_BRANCH = (
  "Möbius's own source is on a work branch instead of main, so this update "
  "was not installed. Ask an agent in chat to switch it back to main (your "
  "work on that branch is kept), then restart to finish it."
)


def _work_branch_holds_the_swap(repo: Path, record: PreparedUpdate) -> bool:
  """Whether this boot must leave a prepared update for a later restart
  because a work branch is checked out.

  The swap needs ``LOCAL_BRANCH`` (``require_update_branch``). Restart
  admission refuses while the branch is off it, but the branch can change
  after admission: during the drain, or before a host-replaced container
  boots. Refusing here would refuse every boot of this image, so the boot
  serves the source as it is and the update stays prepared.

  That source is the previous release, which cannot know why its update did
  not install, and would offer restarting again and again. So the boot also
  writes the rollback receipt, as a returned update does (``_settle_reverted``):
  the previous release then shows the update as needing repair, hands the
  instruction to Ask Möbius, and its scheduled runner reports it. The next
  boot clears it (``_release_work_branch_hold``) unless the branch still holds
  the update, and the swap clears it when it installs (``_finish_swap``).
  """
  try:
    require_update_branch(repo)
  except PlatformUpdateError:
    log.warning(
      "platform boot: a work branch is checked out, so the prepared update "
      "waits for a restart from %s", LOCAL_BRANCH,
    )
    try:
      _write_rolled_back_flag(record["target"], _HELD_FOR_WORK_BRANCH)
    except OSError:
      # The receipt only explains the hold; the boot must not fail over it.
      log.warning("platform boot: could not write the work-branch receipt", exc_info=True)
    return True
  return False


# The receipt is a commit id, a newline and the sentence; anything larger is
# not one this boot wrote.
_HOLD_RECEIPT_LIMIT = 64 + 1 + len(_HELD_FOR_WORK_BRANCH.encode("utf-8"))


def _release_work_branch_hold() -> None:
  """Drop a receipt only ``_work_branch_holds_the_swap`` wrote; a returned
  update's receipt stays until its own owner clears it.

  Best effort and bounded: this only tidies a notice, and it runs on every
  boot, so an unreadable, oversized or unknown receipt is left alone and no
  read, decode or removal error may stop the boot."""
  try:
    if not ROLLED_BACK_FLAG.is_file():
      return
    with ROLLED_BACK_FLAG.open("rb") as receipt:
      data = receipt.read(_HOLD_RECEIPT_LIMIT + 1)
    if len(data) > _HOLD_RECEIPT_LIMIT:
      return
    _target, _, error = data.decode("utf-8").partition("\n")
    if error.strip() == _HELD_FOR_WORK_BRANCH:
      ROLLED_BACK_FLAG.unlink(missing_ok=True)
  except (OSError, ValueError):
    log.warning("platform boot: left the rollback receipt as it is", exc_info=True)


def activate_prepared_update_for_this_image(
  repo: Path, record: PreparedUpdate,
) -> str:
  """Swap in an update that needs this image, from this image's own boot, and
  merge the late edits back. The caller holds the reconcile lock."""
  if not (
    record["state"] == "prepared" and record["requires_image"]
    and frozen_image_sha() == record["target"]
  ):
    raise BootTransactionError("this image is not the update's target")
  try:
    swapped = _swap_in(repo, record)
  except Exception as exc:
    raise BootTransactionError(f"could not swap in the update: {exc}") from exc
  return _replay_late_edits(repo, swapped)


def _settle_swap(repo: Path, record: PreparedUpdate) -> str:
  """Finish a swap on the image it belongs to, wherever a crash left it."""
  if _replay_parked(record):
    return "conflict"
  local = _local_branch(repo)
  position = _swap_position(repo, record, _rev(repo, local))
  if position == "not_swapped":
    # Died after recording the swap, before the checkout moved (the guard
    # has already unwound any carried edits): swap in again from here.
    prepared = PreparedUpdate(**{
      **record, "state": "prepared", "late": None, "late_committed": None,
      "replayed": None,
    })
    try:
      record = _swap_in(repo, prepared)
    except Exception as exc:
      raise BootTransactionError(f"could not swap in the update: {exc}") from exc
    return _replay_late_edits(repo, record)
  if position == "pending":
    _finish_swap(repo, record)
    return _replay_late_edits(repo, record)
  if position == "replayed":
    head = _rev(repo, local)
    if not record["replayed"] or not record["booted_tree"]:
      # Died after the merge-back moved the checkout, before recording it.
      # Once recorded, keep that identity: descendants may be owner commits,
      # which a later image rollback must not mistake for the original boot.
      _write_prepared_update(PreparedUpdate(**{
        **record, "replayed": record["replayed"] or head,
        "booted_tree": record["booted_tree"] or _working_tree_oid(repo, head),
      }))
    return "replayed"
  raise BootTransactionError(
    f"the checkout at {_short(_rev(repo, local))} is neither the update, "
    "its merge-back, nor the saved previous state",
  )


_FAILED_STARTUP_CHECK = (
  "The updated version failed its startup check, so Möbius returned to the "
  "previous version with your recent edits."
)
_REPLACEMENT_NOT_KEPT = (
  "The new container was not kept, so Möbius returned to the previous "
  "version with your recent edits."
)


def revert_failed_update(repo: Path = PLATFORM_REPO) -> bool:
  """Boot, after the swapped-in update failed its import probe: return to the
  swap's own saved previous state. Returns whether anything was reverted."""
  with _reconcile_flock():
    journal = _read_reconcile_journal()
    if journal.get("revert"):
      revert = journal["revert"]
      _revert_swap(repo, revert["record"], reason=revert["reason"])
      return True
    record = read_prepared_update()
    if record is None or record["state"] != "swapped" or not record["late"]:
      return False
    _revert_swap(repo, record, reason=_FAILED_STARTUP_CHECK)
    return True


def _revert_swap(repo: Path, record: PreparedUpdate, *, reason: str) -> None:
  """Own a forced return to saved late source through receipt settlement.

  The existing checkout journal retains the swap and every recovery identity
  across abort/reset, receipt publication and retirement of the swapped record.
  A death after writing prepared therefore still finishes this same revert.
  """
  local = _local_branch(repo)
  journal = _read_reconcile_journal()
  if journal.get("revert"):
    saved = journal["revert"]
    if saved["record"]["prepared"] != record["prepared"]:
      raise BootTransactionError("Another image revert owns checkout recovery")
    record, reason = saved["record"], saved["reason"]
  else:
    current = _rev(repo, local)
    if _swap_position(repo, record, current) == "unknown":
      raise BootTransactionError("Image rollback does not own the served branch")
    _write_reconcile_pre(record["late"], current,
                         revert={"record": record, "reason": reason})
    journal = _read_reconcile_journal()
  if _rev(repo, local) not in {journal["pre"], journal["tip"]}:
    raise BootTransactionError("Image rollback branch changed; recovery marker retained")
  # Snapshots are journaled by _keep_set_aside before they return, including
  # a resolver answer whose worktree may be removed before a process dies.
  if _replay_parked(record):
    flag = _read_conflict_flag() or {}
    worktree = Path(str(
      (flag.get("overlay") or {}).get("worktree") or _overlay_candidate_path(repo)
    ))
    # Its snapshot cannot hold a checkout inside it: stop, never delete one.
    if worktree.is_dir() and _nested_checkouts_under(worktree):
      raise BootTransactionError("A Git checkout is inside the resolver's copy; recovery marker retained")
    _set_aside_resolver_work(repo, worktree)
    if not _remove_resolver_copy(repo, worktree):
      raise BootTransactionError("A Git checkout is inside the resolver's copy; recovery marker retained")
    CONFLICT_FLAG.unlink(missing_ok=True)
  _set_aside_unsaved_update_work(repo, local, record)
  _abort_interrupted(repo)
  if _rev(repo, local) not in {journal["pre"], journal["tip"]}:
    raise BootTransactionError("Image rollback branch changed; recovery marker retained")
  _reset_hard_to(repo, local, record["late"])
  if not _forced_checkout_matches_target(repo, record["late"], journal["tip"]):
    raise BootTransactionError("Image rollback checkout incomplete; recovery marker retained")
  refs = _read_reconcile_journal().get("saved_refs", [])
  _settle_reverted(repo, record, reason=reason, set_aside=" and ".join(refs) or None)
  _clear_reconcile_pre()
  # Only after checkout and receipt settlement may the saved WIP unwind.
  # A death here is handled by the ordinary marker-free boot unwind.
  _restore_working_edits(repo, local)


def _set_aside_unsaved_update_work(
  repo: Path, local: str, record: PreparedUpdate,
) -> list[str]:
  """Keep owner history, files, staging and index flags before forced revert.

  Unchanged boot state is already saved. A working-tree-only comparison misses
  staged-only blobs, intent-to-add and ignored obstructions the reset removes.
  """
  head = _rev(repo, local) or _rev(repo, "HEAD")
  if not head or not record["late"]:
    return []
  if (_index_needs_preservation(repo, head)
      or _ignored_checkout_obstructions(repo, record["late"])):
    work_ref, index_ref = _preserve_checkout_state(repo, head, record["late"])
    return [ref for ref in (work_ref, index_ref) if ref]
  tree = _working_tree_oid(repo, head)
  # No new work means both the original swap identity and its saved tree.
  # Equal contents alone miss empty commits and changes followed by reverts.
  swap_heads = {record["late"], record["late_committed"], record["prepared"], record["replayed"]}
  if (head in swap_heads
      and tree in {_commit_tree_oid(repo, record["late"]), record["booted_tree"]}):
    return []
  if tree == _commit_tree_oid(repo, head):
    # The existing tip roots all intervening owner history; no snapshot needed.
    return [_keep_set_aside(repo, head)]
  commit = app_git._run(
    repo, "commit-tree", tree, "-p", head, "-m",
    "platform: work set aside when an update's image was not kept",
  ).stdout.strip()
  return [_keep_set_aside(repo, commit)]


def _set_aside_resolver_work(repo: Path, worktree: Path | None = None) -> list[str]:
  """Preserve the complete resolver checkout before removing its worktree."""
  worktree = worktree or Path(str(
    ((_read_conflict_flag() or {}).get("overlay") or {}).get("worktree")
    or _overlay_candidate_path(repo)
  ))
  head = _rev(worktree, "HEAD") if (worktree / ".git").exists() else ""
  if not head:
    return []  # A resumed revert may already have removed the journaled worktree.
  # Removal displaces all ignored files, not just target checkout obstructions.
  ignored = _git("ls-files", "--others", "--ignored", "--exclude-standard", "-z",
                 repo=worktree).stdout.split("\0")
  refs = _preserve_checkout_state(
    worktree, head, head, force_paths=[path for path in ignored if path],
  )
  return [ref for ref in refs if ref]


def _candidate_state(worktree: Path) -> str | None:
  """Everything removing the candidate would discard: staged tree, files and
  ignored files (``_set_aside_resolver_work`` keeps the same set)."""
  if not (worktree / ".git").exists():
    return None
  head = _rev(worktree, "HEAD")
  ignored = [
    path for path in _git(
      "ls-files", "--others", "--ignored", "--exclude-standard", "-z", repo=worktree,
    ).stdout.split("\0") if path
  ]
  staged = _git("write-tree", repo=worktree, check=False)
  index = staged.stdout.strip() if staged.returncode == 0 else "unmerged"
  return f"{_working_tree_oid(worktree, head, force_paths=ignored)}:{index}"


def _keep_candidate_edits(repo: Path, worktree: Path, admitted: str | None) -> list[str]:
  """Set aside candidate work made after a finish froze its answer.

  The finish never reads the candidate again, so whatever changed there
  since ``admitted`` would otherwise be lost when the candidate is removed
  or re-parked. Edits landing after this check and before that removal (an
  unavoidable sub-second race with outside writers) are not covered.
  """
  if admitted is None or _candidate_state(worktree) in {None, admitted}:
    return []
  refs = _set_aside_resolver_work(repo, worktree)
  if refs:
    log.warning(
      "platform overlay finish kept candidate edits made while it ran: %s",
      ", ".join(refs),
    )
  return refs


def _keep_set_aside(repo: Path, commit: str) -> str:
  stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
  ref = f"{_SET_ASIDE_PREFIX}/{stamp}"
  _git("update-ref", ref, commit, repo=repo)
  journal = _read_reconcile_journal()
  if journal.get("revert"):
    _write_reconcile_pre(journal["pre"], journal["tip"],
                         saved_refs=[*journal.get("saved_refs", []), ref],
                         revert=journal["revert"])
  return ref


def _settle_reverted(
  repo: Path, record: PreparedUpdate, *, set_aside: str | None, reason: str,
) -> PreparedUpdate:
  """The previous version is back: keep the update prepared, so the owner can
  retry Finish or cancel it, and say what happened."""
  restore = record["restore"]
  if restore is not None:
    # The previous version's own bookkeeping, not the update's.
    if restore.get("upstream"):
      _set_upstream(repo, str(restore["upstream"]))
    else:
      _clear_upstream(repo)
    if restore.get("activation") is not None:
      _atomic_write_text(RESTART_NEEDED_FLAG, str(restore["activation"]))
    else:
      RESTART_NEEDED_FLAG.unlink(missing_ok=True)
  prepared = PreparedUpdate(**{
    **record, "state": "prepared", "late": None, "late_committed": None,
    "replayed": None, "replayed_boot": None, "operation": None, "restore": None,
    "booted_tree": None,
  })
  if set_aside:
    reason += f" Work made on the new version is kept at {set_aside}."
  # The receipt must name the saved refs before the swapped record retires;
  # the checkout journal is cleared by its owner only after both writes.
  _write_rolled_back_flag(record["target"], reason)
  _write_prepared_update(prepared)
  # Legacy reverted records have no checkout journal. Journal-owned reverts
  # cannot unwind yet: _restore_working_edits refuses while that owner exists.
  _restore_working_edits(repo, _local_branch(repo))
  return prepared


def complete_platform_swap(repo: Path = PLATFORM_REPO) -> str | None:
  """Startup, before chats resume: finish what boot left of a swap.

  The boot transaction normally left nothing. This covers an image that ran
  none: its shell revert (``reverted``), or a swap it served without merging
  the late edits back first. Returns ``replayed``, ``conflict`` (parked for
  the resolver), ``reverted``, ``not_swapped``, ``unknown``, or None.
  """
  if read_prepared_update() is None and not RECONCILE_PRE_FLAG.exists():
    return None  # Nothing to finish; no lock, as on most boots.
  with _reconcile_flock():
    journal = _read_reconcile_journal()
    if journal.get("revert"):
      revert = journal["revert"]
      _revert_swap(repo, revert["record"], reason=revert["reason"])
      return "reverted"
    record = read_prepared_update()
    if record is None:
      return None
    local = _local_branch(repo)
    if record["state"] == "reverted":
      _settle_reverted(repo, record, set_aside=None, reason=_FAILED_STARTUP_CHECK)
      return "reverted"
    if record["state"] != "swapped" or not record["late"]:
      return None
    head = _rev(repo, local)
    position = "parked" if _replay_parked(record) else _swap_position(
      repo, record, head,
    )
    if position == "not_swapped":
      # The checkout never moved (the swap failed or boot restored it), so
      # there is nothing to merge back: the update is still just prepared.
      _restore_working_edits(repo, local)
      _write_prepared_update(PreparedUpdate(**{
        **record, "state": "prepared", "late": None, "late_committed": None,
        "replayed": None,
      }))
      return "not_swapped"
    if position == "unknown":
      # As in the boot transaction: never resume work on a checkout that
      # cannot be placed relative to its update.
      raise BootTransactionError(
        f"the checkout at {_short(head)} is neither the swapped update, its "
        "merge-back, nor the saved previous state",
      )
    outcome = "conflict" if position == "parked" else "replayed"
    if position == "pending":
      # This process imported the update before its late edits merged back,
      # so it cannot have loaded them: merge now and record the restart that
      # loads them. The record stays, so the next boot can still return a
      # tree that cannot start to the saved previous state.
      outcome = _replay_late_edits(
        repo, record, serving_boot=_current_boot_id(),
      )
      if outcome == "replayed":
        _record_update_activation(
          repo, _rev(repo, local), recorded_upstream_sha(repo),
        )
    elif position == "replayed" and record["replayed"] != head:
      _write_prepared_update(PreparedUpdate(**{**record, "replayed": head}))
    # The source moved while the server was down: install a changed
    # dependency lock, then drop the stamp so the watcher's startup check
    # rebuilds the shell against it.
    moved = _activation_paths_between(repo, record["late"], _rev(repo, local))
    if any(path in _FRONTEND_DEPENDENCY_INPUTS for path in moved):
      installed, error = _sync_frontend_dependencies(repo)
      if not installed:
        log.error("platform: frontend dependencies for the update failed: %s", error)
    _invalidate_frontend_build_stamp(repo)
    return outcome


def confirm_platform_swap_loaded(repo: Path = PLATFORM_REPO) -> bool:
  """End of startup: this server is running the merged-back late edits.

  That confirms an update no controller replacement is verifying, so the boot
  no longer needs to be able to return to the previous state. An update bound
  to a replacement waits for that exact operation instead
  (``finalize_confirmed_update``): the controller can still roll the image
  back. A server started from other source (the baked floor) leaves the record
  for the next platform boot.
  """
  record = read_prepared_update()
  # A replacement-bound update belongs to its controller, not this boot.
  # Its late-edit resolver may hold the reconciliation lock while testing;
  # waiting for that lock here would stop HTTP readiness until it finishes.
  # Server-owned confirmation still rechecks ownership under the lock below.
  if record is None or record["operation"] is not None:
    return False
  with _reconcile_flock():
    record = read_prepared_update()
    if (
      record is None or record["state"] != "swapped"
      or record["operation"] is not None
      or not _serves_replayed(record, repo)
    ):
      return False
    _retire_swap(repo, record)
    return True


def _serving_settled_update(record: PreparedUpdate, repo: Path) -> bool:
  """Whether this process is the update's target image serving its merged
  platform tree: the local half of every retirement."""
  return (
    record["state"] == "swapped" and record["requires_image"]
    and bool(record["replayed"])
    and frozen_image_sha() == record["target"]
    and _serves_replayed(record, repo)
  )


def status_reports_bound_operation(status: dict, record: PreparedUpdate) -> bool:
  """Whether a controller status is about exactly the record's bound
  replacement: its operation or nonce, its release, and on Railway its image."""
  operation = record["operation"]
  if operation is None or status.get("expected_sha") != record["target"]:
    return False
  if operation["controller"] == "railway":
    return status.get("operation_id") == operation["id"] and (
      not record["image_digest"]
      or status.get("image_digest") == record["image_digest"]
    )
  return status.get("request_nonce") == operation["id"]


def reconcile_bound_operation(status: dict, repo: Path = PLATFORM_REPO) -> str | None:
  """Apply the bound replacement's reported outcome to the update record.

  ``status`` is the controller's current report, read outside the lock. Only
  a report about exactly the bound operation counts. Its success retires the
  update, and only while this process is the update's target image serving
  its merged platform tree. A replacement that ended without booting the
  target (it failed, found nothing to change, or was rolled back before the
  swap) releases the binding so Finish can try again. Returns ``retired``,
  ``unbound``, or None. Idempotent.
  """
  # Settings polls this; skip the lock unless a binding could be affected.
  unlocked = read_prepared_update()
  if unlocked is None or not status_reports_bound_operation(status, unlocked):
    return None
  with _reconcile_flock():
    record = read_prepared_update()
    if record is None or not status_reports_bound_operation(status, record):
      return None
    state = status.get("state")
    if state == "succeeded" and _serving_settled_update(record, repo):
      _retire_swap(repo, record)
      return "retired"
    if record["state"] == "prepared" and state in {
      "no_change", "failed", "rolled_back",
    }:
      _write_prepared_update(PreparedUpdate(**{**record, "operation": None}))
      return "unbound"
    return None


def unbind_update_operation(
  target_sha: str, operation: dict, repo: Path = PLATFORM_REPO,
) -> None:
  """Release a binding whose replacement definitively never started. Only
  that exact binding on a still-prepared update is released."""
  with _reconcile_flock():
    record = read_prepared_update()
    if (
      record is not None and record["state"] == "prepared"
      and record["target"] == target_sha
      and record["operation"] == _valid_operation(operation)
    ):
      _write_prepared_update(PreparedUpdate(**{**record, "operation": None}))


def keep_settling_update(repo: Path = PLATFORM_REPO) -> None:
  """The owner's decision to keep an update whose replacement can no longer be
  confirmed (the controller is unavailable). Only the update's target image,
  serving its merged platform tree, may keep it."""
  with _reconcile_flock():
    record = read_prepared_update()
    if (
      record is None or record["operation"] is None
      or not _serving_settled_update(record, repo)
    ):
      raise PlatformUpdateError("update_not_settling")
    _retire_swap(repo, record)


def _net_overlay_commit(repo: Path, target: str, tree: str, source: str) -> str:
  """Place the local delta ``tree`` on ``target``; never rewrite the live branch.

  The delta becomes one labelled commit per local unit of ``source``
  (``app_git.unit_chain``), so the next update can still tell the units apart
  and retire one whose pull request merged. Prepare, the resolver's continue
  and boot's late-edit replay all commit through here. If the chain cannot be
  built or does not reproduce ``tree`` exactly, it falls back to the single
  ``platform-local-tree`` commit older updaters made, which the next update
  expands back into units.
  """
  target_tree = _commit_tree_oid(repo, target)
  if not target_tree:
    raise PlatformUpdateError("The reviewed upstream tree is unavailable.")
  if tree == target_tree:
    return target
  try:
    return app_git.unit_chain(
      repo, target, tree, app_git.overlay_units(repo, source, target),
      resolution=app_git.OverlayUnit(
        slug=f"update-resolution-{target[:8]}", disposition="local-only",
        pr=None, subject="Reconcile local platform source with reviewed upstream",
        body=f"Previous local source: {source}", commits=(), paths=(),
      ),
    )
  except Exception:
    # Units only label history, and boot's late-edit replay runs through
    # here: no labelling failure may fail an update the one commit can carry.
    log.warning("platform: unit chain failed; committing one overlay", exc_info=True)
    return _single_overlay_commit(repo, target, tree, source)


def _single_overlay_commit(repo: Path, target: str, tree: str, source: str) -> str:
  """The whole local delta as one commit, as updaters before unit chains made it."""
  message = app_git.overlay_message(
    "Reconcile local platform source with reviewed upstream",
    unit=app_git.LEGACY_OVERLAY_UNIT, disposition="local-only",
    body=f"Previous local source: {source}",
  )
  return app_git._run(
    repo, "commit-tree", tree, "-p", target, "-m", message,
  ).stdout.strip()


def _working_overlay_commit(repo: Path, parent: str, tree: str) -> str:
  """Carry uncommitted edits temporarily so they can be unwound after Apply."""
  if tree == _commit_tree_oid(repo, parent):
    return parent
  return app_git._run(
    repo, "commit-tree", tree, "-p", parent, "-m",
    app_git.overlay_message(
      "platform: working edits carried across update",
      unit=app_git.OVERLAY_WORKING_UNIT, disposition="wip",
    ),
  ).stdout.strip()


def _record_update_activation(
  repo: Path, head: str | None, target: str | None, *, read_host: bool = False,
) -> PlatformActivationImpact:
  """Record what the running process still owes for the release at ``head``.

  Compare what this process imported to the new head, not only the incoming
  target: local commits made while uvicorn ran are part of the same remainder.
  The marker always records host work; ``read_host`` (the owner's Apply
  response) only discounts certified host work in the returned impact.
  """
  served = _served_platform_sha()
  changed_paths = _activation_paths_between(repo, served, head)
  release = target or _contained_official_source(repo)
  image_owed = _image_work_owed(repo, changed_paths, release)
  served_restart = _served_boot_restart(changed_paths, image_owed)
  incoming_impact = platform_activation.classify_activation(
    image_owed, served_restart_paths=served_restart,
  )
  if incoming_impact["level"] != platform_activation.ActivationLevel.LIVE.value:
    mark_activation_needed(
      head or "", sorted({*image_owed, *served_restart}),
      upstream_sha=target, repo=repo,
    )
  return _platform_activation_impact(
    repo, served_to_head=changed_paths, release=release, read_host=read_host,
  )


def continue_platform_overlay_update(repo: Path = PLATFORM_REPO) -> str:
  """Finish one parked resolution.

  An update's answer becomes a prepared update: committed on the reviewed
  release and checked on the frozen copy, then swapped in at the next shutdown
  (``prepared``). The live checkout is untouched until then. Late edits parked
  after an update's boot merge into the live checkout directly (``updated``,
  ``conflict`` or ``rolled_back``).

  This synchronous form runs in the caller's process. Agents finish through
  ``finish_platform_overlay_update``, which the backend owns past a turn.
  """
  with _reconcile_flock():
    flag, parked, answer = _parked_answer(repo)
    candidate = _candidate_state(_parked_worktree(repo, parked))
    return _continue_parked_resolution(repo, flag, parked, answer, candidate)[0]


def _parked_worktree(repo: Path, parked: dict) -> Path:
  return Path(str(parked.get("worktree") or _overlay_candidate_path(repo)))


def _refuse_checkout_in_resolver_copy(worktree: Path) -> None:
  """Refuse, before anything is read or moved, to finish a parked merge whose
  copy holds a Git checkout: finishing removes that copy whole."""
  if worktree.is_dir() and _nested_checkouts_under(worktree):
    raise PlatformUpdateError("resolver_nested_checkout")


def _parked_answer(repo: Path) -> tuple[dict, dict, str]:
  """The parked net merge and its resolver's staged answer tree.

  Refuses an incomplete park or a stale/unstaged answer; the caller holds the
  reconcile lock.
  """
  flag = _read_conflict_flag() or {}
  parked = flag.get("overlay") or {}
  if parked.get("mode") != "net":
    raise PlatformUpdateError("No parked net-tree platform resolution.")
  worktree = _parked_worktree(repo, parked)
  if (
    not parked.get("target") or not parked.get("served")
    or not (worktree / ".git").exists()
  ):
    raise PlatformUpdateError("The parked net merge is incomplete.")
  _refuse_checkout_in_resolver_copy(worktree)
  return flag, parked, _resolved_tree(parked, worktree)


def _continue_parked_resolution(
  repo: Path, flag: dict, parked: dict, answer: str, candidate: str | None,
  progress: Callable[[PlatformUpdatePhase], None] | None = None,
) -> tuple[str, str | None]:
  """Finish ``parked`` with exactly the answer tree read under this lock.

  Returns the outcome and its cause (a rollback's or failed transition's).
  Nothing after this point reads the candidate's files, so edits made there
  while the checks run cannot change what is checked or committed. Edits
  made since ``candidate`` (its state when the answer was read) are set
  aside, never discarded, wherever the candidate is removed or re-parked.
  """
  local = _local_branch(repo)
  target = str(parked.get("target") or "")
  source = str(parked.get("served") or "")
  worktree = _parked_worktree(repo, parked)
  baseline = [candidate]

  def keep_candidate() -> None:
    if _keep_candidate_edits(repo, worktree, baseline[0]):
      baseline[0] = _candidate_state(worktree)

  if parked.get("restore"):
    return _finish_parked_restore(repo, flag, parked, answer, keep_candidate, progress)
  if parked.get("stage") == "working":
    committed = str(parked.get("right") or "")
    resolved_working = (
      _working_overlay_commit(repo, committed, answer), str(parked.get("pre")),
    )
  else:
    committed = _net_overlay_commit(repo, target, answer, source)
    resolved_working = None
  # A committed update answer is prepared and swapped in at shutdown. A
  # conflict with the owner's own uncommitted edits, from an ordinary Apply,
  # and late edits after a swap finish on the live checkout under the lock.
  if not parked.get("replay") and parked.get("stage") != "working":
    # Check the committed bytes, as prepare_reviewed_update does, never the
    # candidate's working files, which its resolver can still edit.
    _prepare_committed(
      repo, snapshot=source, prepared=committed, target=target,
      image_digest=parked.get("image_digest"), progress=progress,
    )
    keep_candidate()
    _remove_resolver_copy(repo, worktree)
    if flag.get("chat_id"):
      _atomic_write_text(_completed_resolver_path(repo), json.dumps({
        "target": target, "chat_id": flag["chat_id"],
      }))
    CONFLICT_FLAG.unlink(missing_ok=True)
    return "prepared", None
  # Late edits were parked against the booted update; live edits made since
  # that boot merge with the answer from there, and are unwound again below.
  live = str(parked.get("live") or source)
  late_working = str(parked.get("pre") or "")
  if (
    parked.get("replay") and resolved_working is None
    and late_working and late_working != source
  ):
    # The committed late edits are resolved; the uncommitted ones saved at
    # the swap still follow, exactly as boot merges them after a clean
    # committed part. Other chats can still edit live meanwhile; the later
    # carried merge below reconciles their work against this answer.
    late = app_git.merge_refs(repo, late_working, committed, merge_base=source)
    if late.status == "conflict":
      keep_candidate()
      outcome = _park_net_conflict(
        repo, _Carried(served=source, pre=late_working, working=late_working),
        target, source=late_working, right=committed, base=source,
        stage="working", reconciliation=app_git.ReconciliationReceipt(),
      )
      _write_conflict_flag(
        target, outcome.conflict_paths, flag.get("chat_id"),
        overlay={**(outcome.overlay or {}), "replay": True, "live": live},
      )
      return outcome.status, None
    if not late.merged_tree_oid:
      raise PlatformUpdateError("The late working-tree merge returned no tree.")
    resolved_working = (
      _working_overlay_commit(repo, committed, late.merged_tree_oid),
      late_working,
    )
  record = read_prepared_update() if parked.get("replay") else None
  if record is not None and not record["booted_tree"]:
    # The boot established only the update; the answer is resolver work,
    # which a revert sets aside (``_set_aside_unsaved_update_work``).
    # Recorded before the merge clears the conflict flag, after which a boot
    # would take the merged tree for its own (``_settle_swap``).
    _write_prepared_update(PreparedUpdate(**{
      **record, "booted_tree": _commit_tree_oid(repo, record["prepared"]),
    }))
  _reattach_detached_head(repo, local)
  carried = _carry_working_edits(repo, local)
  if parked.get("replay") and resolved_working is not None:
    # A late in-progress edit was resolved against the booted update; it
    # returns uncommitted on top of whatever is live now.
    resolved_working = (resolved_working[0], carried.pre)
  try:
    keep_candidate()  # A fresh conflict re-parks the candidate.
    outcome = _merged_candidate(
      repo, carried, target,
      app_git.merge_refs(repo, carried.served, committed, merge_base=live),
      right=committed, base=live,
      reconciliation=app_git.ReconciliationReceipt(),
      resolved_working=resolved_working,
    )
    if isinstance(outcome, ReconcileResult):
      _write_conflict_flag(
        target, outcome.conflict_paths, flag.get("chat_id"),
        overlay={**(outcome.overlay or {}), "replay": True, "live": carried.served},
      )
      return outcome.status, None
    result = _finalize_update(
      repo, local, pre=carried.pre, tip=outcome.tip, target=target,
      release=None if parked.get("replay") else target,
      progress=progress, reconciliation=outcome.reconciliation,
      # A late-edit merge replaces no local chain; the swap recorded it.
      overlay=None if parked.get("replay") else outcome.overlay,
      keep_candidate=keep_candidate,
    )
  finally:
    _restore_working_edits(repo, local)
  if result.status != "updated":
    return result.status, result.error
  # A late-edit merge's ``target`` is local; the swap recorded the release.
  release = recorded_upstream_sha(repo) if parked.get("replay") else target
  if flag.get("chat_id"):
    _atomic_write_text(_completed_resolver_path(repo), json.dumps({
      "target": release, "chat_id": flag["chat_id"],
    }))
  # Record what the checkout holds once transient edit commits are unwound.
  head = _rev(repo, local)
  _record_update_activation(repo, head, release)
  if not parked.get("replay"):
    return result.status, None
  # The server booted before these edits returned, so it still owes the
  # restart that loads them. The swap stays until a later boot serves them
  # (``confirm_platform_swap_loaded``) or its bound replacement confirms it,
  # so that boot can still return a merged tree that cannot start.
  record = read_prepared_update()
  if record is not None:
    _write_prepared_update(PreparedUpdate(**{
      **record, "replayed": head,
      "replayed_boot": _current_boot_id(),
    }))
  return result.status, None


def _parked_left(parked: dict) -> str:
  """The local side the parked candidate merges from: the saved working
  snapshot, else the served commit minus set-aside merged copies (``left``)."""
  if parked.get("stage") == "working":
    return str(parked.get("pre") or "")
  return str(parked.get("left") or parked.get("served") or "")


def _resolved_tree(parked: dict, worktree: Path) -> str:
  """The resolver's staged answer, only while its parked merge is intact."""
  left = _parked_left(parked)
  right = str(parked.get("right") or "")
  merging = app_git.merge_in_progress(worktree)
  active_merge = (
    merging and _rev(worktree, "HEAD") == left
    and _rev(worktree, "MERGE_HEAD") == right
  )
  committed_merge = (
    not merging and _rev(worktree, "HEAD^1") == left
    and _rev(worktree, "HEAD^2") == right
  )
  if not (active_merge or committed_merge):
    raise PlatformUpdateError(
      "The parked merge is no longer in progress against its reviewed source. "
      "Abandon this resolution and review the update again."
    )
  if app_git.has_unresolved_conflicts(worktree):
    raise PlatformUpdateError("Unresolved files remain in the candidate worktree.")
  if committed_merge:
    # Git removes MERGE_HEAD after commit, so the ordinary unresolved check
    # cannot see markers that were mistakenly committed as the resolution.
    markers = _git(
      "grep", "-lE", r"^(<<<<<<< |>>>>>>> )", repo=worktree, check=False,
    )
    if markers.returncode != 1:
      raise PlatformUpdateError(
        "Conflict markers remain in the committed candidate resolution."
      )
  # write-tree reads the index, but a resolver can fix staged markers or add
  # files without staging the final bytes. Never take a stale index or
  # silently publish an untracked scratch file: require an explicit git add.
  tree = _git("write-tree", repo=worktree).stdout.strip()
  if _working_tree_oid(worktree, _rev(worktree, "HEAD")) != tree:
    raise PlatformUpdateError(
      "Stage every intended resolution before continuing the update."
    )
  return tree


def abandon_platform_overlay_update(repo: Path = PLATFORM_REPO) -> str:
  """Drop a parked tree merge and keep serving the pre-update tree."""
  with _reconcile_flock():
    record = read_prepared_update()
    if record is not None and record["operation"] is not None and _replay_parked(record):
      # Dropping it would clear the record that can still return this image
      # update to its previous state; the late edits must be resolved.
      raise PlatformUpdateError("replay_conflict_must_finish")
    _drop_parked_resolution(repo)
    return "abandoned"


def _drop_parked_resolution(repo: Path) -> None:
  """Drop the parked merge; the caller holds the lock. An update's frozen copy
  is removed. A restore's is left whole and marked: its resolver, or anything
  that started, may still write there, and no check can tell when it stops.
  Nothing in Möbius deletes a marked copy."""
  flag = _read_conflict_flag() or {}
  parked = flag.get("overlay") or {}
  worktree = Path(str(parked.get("worktree") or _overlay_candidate_path(repo)))
  if parked.get("restore"):
    _atomic_write_text(_kept_marker(worktree), (
      "A restore was cancelled, so Möbius left this resolver copy. Once nothing "
      f"works in it: git worktree remove --force {worktree}\n"
    ))
    log.warning("platform: cancelled restore; its resolver copy stays at %s", worktree)
  elif not _remove_resolver_copy(repo, worktree):
    raise PlatformUpdateError("resolver_nested_checkout")  # still parked
  CONFLICT_FLAG.unlink(missing_ok=True)
  _restore_working_edits(repo, _local_branch(repo))
  if parked.get("replay"):
    # The late edits stay reachable under their ref; stop holding resumes.
    PREPARED_UPDATE_PATH.unlink(missing_ok=True)


def _pass_would_deepen(repo: Path, served: str, target: str) -> bool:
  """Whether a pass from ``served`` to ``target`` reaches its deepening fetch.

  Answers ``_reconcile_pass``'s own question without writing anything: the
  pass deepens a shallow clone unless it returns first (the release is already
  contained, or a merge is parked) or fast-forwards a tip that carries no
  working edits. The carry commits when ``git status`` lists something,
  which is asked here read-only; an interrupted merge counts too, since the
  pass aborts it and carries what is left. Never narrower than the pass: a
  wrong yes only deepens early, and the one carry a clean status hides, a
  tracked runtime file leaving the index, needs a local commit that tracks
  it, which already keeps the tip from fast-forwarding.
  """
  if not _is_shallow(repo) or _is_ancestor(repo, target, served):
    return False
  if _parked_overlay_for(repo, served) is not None:
    return False
  carries = _reconcile_in_progress(repo) or app_git.worktree_dirty(repo)
  return carries or not _is_ancestor(repo, served, target)


def _deepen_before_stable_review(repo: Path, served: str) -> None:
  """Complete a shallow clone's history before a Stable review binds to it.

  A Stable check fetches ``stable``, so on this channel the clone's shallow
  boundary is part of every plan's evidence, and image-seeded clones are
  shallow: a review of one that Apply would deepen
  (``_deepen_before_reviewed_pass``) would always be refused once as stale.
  The review asks Apply's own question (``_pass_would_deepen``) and deepens
  first, so the plan it shows is bound to the history Apply will see. A clean
  fast-forward is still not deepened. A fetch that fails changes nothing; the
  review then shows the history it has, and Apply tries again.
  """
  if followed_channel() != platform_channel.STABLE:
    return
  target = _followed_release(repo).sha
  if target and _pass_would_deepen(repo, served, target):
    _fetch_unshallow(repo)


def _deepen_before_reviewed_pass(
  repo: Path, served: str, target: str, evidence: str,
  progress: Callable[[PlatformUpdatePhase], None] | None,
) -> None:
  """Do a reviewed pass's deepening before anything in the checkout moves.

  The fetch follows the clone's own refspec, so it can bring in an official
  branch the plan was not validated against, and deepening shows more of a
  known one's history behind the same tip. Either changes ``evidence``: the
  plan is then stale, and because the pass has not started, HEAD, the index,
  working files, flags and recovery refs are as the owner left them. A fetch
  that fails changes nothing, and the pass plans with the history it reviewed.
  """
  if not _pass_would_deepen(repo, served, target):
    return
  if progress:
    progress(PlatformUpdatePhase.FETCHING)
  _fetch_unshallow(repo)
  if _plan_evidence(repo) != evidence:
    raise PlatformUpdateError("update_plan_stale")


def _reconcile_under_lock(
  repo: Path,
  *,
  target_ref: str = DEFAULT_TARGET_REF,
  plan_id: str | None = None,
  current_sha: str | None = None,
  image_digest: str | None = None,
  allow_image_activation: bool = False,
  progress: Callable[[PlatformUpdatePhase], None] | None = None,
  lock_already_held: bool = False,
) -> ReconcileResult:
  """Serialize source updates with startup recovery using RECONCILE_LOCK.

  Owner Apply additionally validates its immutable review plan under the same
  lock and does all its fetching before the pass: deepening that changes the
  evidence the plan was validated against refuses it as stale with the
  checkout untouched. The lock covers source, dependency installation, the
  frontend build and rollback; browser progress reads use the durable phase
  record.
  """
  guard = contextlib.nullcontext() if lock_already_held else _reconcile_flock()
  with guard:
    if plan_id is not None:
      if current_sha is None:
        raise PlatformUpdateError("update_plan_invalid")
      evidence = _validate_update_plan(
        repo,
        plan_id=plan_id,
        current_sha=current_sha,
        target_sha=target_ref,
        image_digest=image_digest,
      )
      if not allow_image_activation:
        base = _git(
          "merge-base", current_sha, target_ref, repo=repo, check=False,
        ).stdout.strip() or current_sha
        # Existing local image drift is an independent remainder. It must not
        # turn an unrelated source-only update into an agent-only dead end.
        # Refuse only when the reviewed incoming release itself needs an image.
        impact = _incoming_activation_impact(repo, base, target_ref)
        if platform_activation.ActivationLevel.IMAGE_REBUILD.value in (
          impact["required_actions"]
        ):
          raise PlatformUpdateError("image_rebuild_required")
      _deepen_before_reviewed_pass(repo, current_sha, target_ref, evidence, progress)
    result = reconcile_clone(
      repo,
      target_ref=target_ref,
      # A reviewed Apply already proved the immutable object exists. Fetching a
      # moving remote again adds latency and changes no reviewed decision, and
      # it deepened above. Unreviewed operator calls refresh first and deepen
      # a shallow replay in the pass.
      fetch_remote=plan_id is None,
      deepen=plan_id is None,
      progress=progress,
    )
    # `upstream` is moved only by a successful/contained reconcile to the
    # fetched release target. Capture its immutable oid before releasing the
    # cross-process lock; local commits on main are intentionally not a
    # hook trust transition.
    return replace(
      result,
      hook_source_sha=_rev(repo, UPSTREAM_BRANCH) or None,
    )


def _short(sha: str | None) -> str:
  return sha[:8] if sha else "-"


# A commit's committer time is part of its id, so an exact commit's readable
# timestamp is kept; an unreadable one is asked again.
_commit_timestamps: dict[tuple[str, str], str] = {}


def _commit_timestamp(repo: Path, sha: str | None) -> str | None:
  """Return one commit's ISO timestamp without trusting display metadata."""
  if not sha:
    return None
  key = (str(repo), sha)
  if key in _commit_timestamps:
    return _commit_timestamps[key]
  value = _git(
    "show", "-s", "--format=%cI", sha, repo=repo, check=False,
  ).stdout.strip()
  try:
    datetime.fromisoformat(value)
  except ValueError:
    return None
  if _OBJECT_ID_RE.fullmatch(sha):
    if len(_commit_timestamps) >= _ANCESTRY_CACHE_LIMIT:
      _commit_timestamps.clear()
    _commit_timestamps[key] = value
  return value


def _last_fetch_timestamp(repo: Path) -> str | None:
  """Return when Git last completed a fetch for this checkout."""
  raw = _git(
    "rev-parse", "--git-path", "FETCH_HEAD", repo=repo, check=False,
  ).stdout.strip()
  if not raw:
    return None
  path = Path(raw)
  if not path.is_absolute():
    path = repo / path
  try:
    current = path.stat()
  except OSError:
    return None
  if not stat.S_ISREG(current.st_mode):
    return None
  return datetime.fromtimestamp(current.st_mtime, timezone.utc).isoformat()


def reconcile_clone_sync() -> str:
  """Prepare installed source locally before uvicorn imports it.

  Only images from before the boot transaction call this; newer images run
  ``settle_prepared_update_for_this_image`` from their own baked checkout,
  which includes this work. The name is the entrypoint contract baked into
  those images. It no longer
  reconciles a remote release: restarting must never become an update. Recovery
  restores interrupted work before completing activation or selecting trusted
  hooks. The shell's separate boot guard remains fail-closed if preparation
  fails or is interrupted.
  """
  # Boot writes the served tree through ``su``, whose login umask can leave
  # rewritten files group-writable, and the served-runtime check then falls
  # back to the baked platform. Files written here keep the image's mode.
  os.umask(0o022)
  try:
    with _reconcile_flock():
      recovery = boot_guard_clean_served_tree(PLATFORM_REPO)
      _normalize_activation_marker()
      _complete_boot_activation(PLATFORM_REPO)
      hooks = _refresh_trusted_hooks(PLATFORM_REPO)
    summary = f"startup[installed] head={_short(_rev(PLATFORM_REPO, 'HEAD'))} {recovery}"
    if hooks:
      summary += f" hooks={hooks}"
    return summary
  except Exception as exc:
    return f"startup[error] {exc!r}"


def _state_for_activation(
  impact: PlatformActivationImpact,
) -> PlatformUpdateState:
  level = impact["level"]
  if level == platform_activation.ActivationLevel.SERVER_RESTART.value:
    return PlatformUpdateState.RESTART_NEEDED
  if level == platform_activation.ActivationLevel.LIVE.value:
    return PlatformUpdateState.UP_TO_DATE
  return PlatformUpdateState.ACTIVATION_NEEDED


def boot_guard_sync() -> str:
  """Shell entry point run after reconcile and before uvicorn.

  Unlike the best-effort reconcile, this deliberately propagates failures: the
  guard is the final proof that the served tree is clean. Booting after a guard
  error would silently bypass the safety boundary it exists to enforce.
  """
  os.umask(0o022)  # As in reconcile_clone_sync: never a group-writable tree.
  with _reconcile_flock():
    return boot_guard_clean_served_tree(PLATFORM_REPO)


def unfinished_update(repo: Path = PLATFORM_REPO) -> UnfinishedUpdate | None:
  """The update that must finish before another starts, if any.

  Derived from records the updater already keeps: the parked merge and the
  activation remainder an update recorded for its release.
  """
  prepared = read_prepared_update()
  flag = _read_conflict_flag() if CONFLICT_FLAG.exists() else None
  if flag and flag.get("upstream"):
    # Parked before its swap, nothing is live yet; parked after it, the
    # update has booted and only its late edits are waiting.
    return UnfinishedUpdate(
      target_sha=prepared["target"] if prepared else str(flag["upstream"]),
      stage="resolve", action="replace",
      cancellable=prepared is None or prepared["state"] == "prepared",
    )
  if prepared and prepared["state"] == "swapped" and prepared["operation"]:
    return UnfinishedUpdate(
      target_sha=prepared["target"], stage="settling", action="none",
      cancellable=False,
    )
  if prepared and prepared["state"] in {"prepared", "swapped"}:
    # Once the target image is running, only its own boot is still owed:
    # another replacement would find nothing to change.
    replace = (
      prepared["requires_image"]
      and frozen_image_sha() != prepared["target"]
    )
    return UnfinishedUpdate(
      target_sha=prepared["target"], stage="finish",
      action="replace" if replace else "restart",
      cancellable=prepared["state"] == "prepared",
    )
  marker = _read_activation_marker()
  if marker and marker["upstream_sha"] and any(
    platform_activation.classify_activation([path])["level"]
    == platform_activation.ActivationLevel.IMAGE_REBUILD.value
    for path in marker["image_paths"]
  ):
    return UnfinishedUpdate(
      target_sha=marker["upstream_sha"], stage="finish", action="replace",
      cancellable=False,
    )
  return None


def _update_in_progress(repo: Path) -> bool:
  """Whether an update has started and not finished: parked on a conflict,
  prepared or settling, or a step a scheduled run still waits on."""
  from app.platform_auto_update import read_state

  return bool(
    CONFLICT_FLAG.exists() or _reconcile_in_progress(repo)
    or unfinished_update(repo) or read_state().get("pending")
  )


def set_release_channel(channel: str, repo: Path = PLATFORM_REPO) -> None:
  """Record the release channel the owner chose, and nothing else.

  Nothing is fetched, installed or removed: the running code stays, and the
  next check compares it with the new channel's release (forward only, see
  ``_followed_release``). Refused while an update is in progress, which was
  reviewed against the other channel's release, while the host helper holds a
  container replacement (queued, running or needing recovery), and while the
  updater is at work (a check, a review or an Apply holds its lock). A plan that was only
  reviewed becomes stale instead (``_plan_evidence``).
  """
  # A hosted instance takes its release from the account service, which
  # serves main only; recording Stable there would promise what it cannot do.
  if (channel == platform_channel.STABLE
      and platform_activation.deployment_kind() == "railway"):
    raise PlatformUpdateError("stable_channel_not_hosted")
  with contextlib.ExitStack() as held:
    try:
      # Held across the write, so no Apply can start between the two.
      held.enter_context(_reconcile_flock(blocking=False))
    except PlatformUpdateError as exc:
      raise PlatformUpdateError("channel_switch_busy") from exc
    if _update_in_progress(repo):
      raise PlatformUpdateError("channel_switch_update_in_progress")
    # A container-only replacement (``scripts/request-container-upgrade.py``)
    # moves the container to a release of main and records no update here, so
    # the host helper's own request and status are the only evidence of it.
    from app import deployment_control  # it imports this module

    if deployment_control.host_replacement_open():
      raise PlatformUpdateError("channel_switch_replacement_in_progress")
    platform_channel.write_channel(channel)


# ── Return to a clean release, and saved changes ─────────────────────────────
#
# Return keeps the local changes as one set-aside ref, then installs the
# official commit they were made on with the updater's own gates. Restore
# merges a saved set back onto whatever runs then, as an update merges local
# work onto a release, and parks a conflict for the same resolver. Nothing
# prunes saved sets (``_pin_retired_local_copies`` drops only ``retired-*``):
# the owner deletes them, and Return is refused while this many are kept.

_SAVED_PREFIX = f"{_SET_ASIDE_PREFIX}/saved-"
SAVED_CHANGES_LIMIT = 10
# ``saved-<UTC time>-<channel>-<the official commit's first 8 digits>``.
_SAVED_NAME = re.compile(r"saved-([0-9]{8}T[0-9]{12}Z)-(main|stable)-([0-9a-f]{8})")
# Uncommitted files are saved as one ordinary unit, so Restore treats them
# like any other local change and they come back committed.
SAVED_UNCOMMITTED_UNIT = "set-aside-uncommitted"
SAVED_UNCOMMITTED_SUBJECT = "Saved uncommitted changes"
_saved_preview_cache: dict[tuple, list] = {}


class SavedUnit(TypedDict):
  subject: str
  disposition: str
  files: int
  # What a restore would do with it now: put it back, nothing because the
  # running code already has it, or stop at a conflict with that code.
  state: Literal["restore", "included", "conflict"]


class SavedChangeSet(TypedDict):
  name: str
  saved_at: str
  channel: str
  # The official commit the changes were made on; None when its short id
  # no longer names exactly one commit the saved changes contain.
  base_sha: str | None
  sha: str
  files: int
  insertions: int
  deletions: int
  units: list[SavedUnit]
  # ``included`` of the units are already in the running code.
  status: Literal["ready", "partly", "included"]
  included: int
  conflict_paths: list[str]


class ReturnResult(TypedDict):
  saved: str
  activation: PlatformActivationImpact | None


class RestoreResult(TypedDict):
  state: Literal["restored", "included", "conflict"]
  restored: int
  included: int
  conflict_paths: list[str]
  activation: PlatformActivationImpact | None


@contextlib.contextmanager
def _local_changes_lock(repo: Path):
  """Hold the updater's lock without waiting for it, and refuse while an
  update, a container replacement or an unfinished merge owns the source,
  as a channel switch does.

  A checkout journal still open owns the source as well: a checkout that
  moved and was never proven waits for boot recovery to put the previous one
  back, and a second action would overwrite or clear the only record of it.
  A detached HEAD is refused rather than reattached, since reattaching moves
  ``main`` before anything is validated. Every refusal here reads only.
  """
  with contextlib.ExitStack() as held:
    try:
      held.enter_context(_reconcile_flock(blocking=False))
    except PlatformUpdateError as exc:
      raise PlatformUpdateError("local_changes_busy") from exc
    if RECONCILE_PRE_FLAG.exists():
      raise PlatformUpdateError("local_changes_recovery_owed")
    if _update_in_progress(repo):
      raise PlatformUpdateError("local_changes_update_in_progress")
    from app import deployment_control  # it imports this module

    if deployment_control.host_replacement_open():
      raise PlatformUpdateError("local_changes_replacement_in_progress")
    require_update_branch(repo)
    if _head_detached(repo):
      raise PlatformUpdateError("platform_source_off_main")
    if _unmerged_paths(repo):
      raise PlatformUpdateError("local_changes_unfinished_merge")
    yield


def _index_path(repo: Path) -> Path:
  path = Path(_git("rev-parse", "--git-path", "index", repo=repo).stdout.strip())
  return path if path.is_absolute() else repo / path


# What a capture's read lock holds instead of an index. Every index Git
# writes begins with "DIRC", so a lock holding exactly this is a capture's.
_CAPTURE_READING = b"mobius: a capture is reading the index\n"


def _index_files(repo: Path) -> tuple[Path, Path, Path]:
  """The shared index, Git's ``index.lock`` beside it, and the private file
  a capture prepares the lock's bytes in (``_prepare_lock``)."""
  index = _index_path(repo)
  return index, index.with_name(f"{index.name}.lock"), index.with_name(f"{index.name}.mobius-swap")


def _file_sha256(path: Path) -> str | None:
  try:
    return hashlib.sha256(path.read_bytes()).hexdigest()
  except FileNotFoundError:
    return None


def _prepare_lock(staged: Path, data: bytes, mtime_ns: int | None = None) -> None:
  """Write ``data`` whole and durably to the private file ``staged``, as a
  new file: after a swap its old name may still be the live index's."""
  staged.unlink(missing_ok=True)
  with open(staged, "xb") as handle:
    handle.write(data)
    handle.flush()
    os.fsync(handle.fileno())
  if mtime_ns is not None:
    os.utime(staged, ns=(mtime_ns, mtime_ns))


def _take_index_lock(repo: Path) -> Path:
  """Take Git's ``index.lock`` as a hard link of the prepared file: it
  appears whole or not at all, and its bytes say whose it is."""
  _index, lock, staged = _index_files(repo)
  try:
    os.link(staged, lock)
  except FileExistsError as exc:
    raise PlatformUpdateError("local_changes_busy") from exc
  return lock


@contextlib.contextmanager
def _index_lock(repo: Path) -> Iterator[None]:
  """Hold Git's own ``index.lock`` while a capture reads, so no Git command
  writes the shared index meanwhile. It holds ``_CAPTURE_READING``, so a
  capture that dies holding it leaves a lock boot can prove is no Git
  writer's (``_release_dead_capture``)."""
  _index, _lock, staged = _index_files(repo)
  _prepare_lock(staged, _CAPTURE_READING)
  try:
    lock = _take_index_lock(repo)
  finally:
    staged.unlink(missing_ok=True)
  try:
    yield
  finally:
    lock.unlink(missing_ok=True)


def _index_file(repo: Path) -> tuple[bytes, int] | None:
  """The shared index file's bytes and modification time, or None."""
  index = _index_path(repo)
  try:
    with open(index, "rb") as handle:
      return handle.read(), os.fstat(handle.fileno()).st_mtime_ns
  except FileNotFoundError:
    return None


def _swap_index(repo: Path, expected: str | None) -> bool:
  """Replace the shared index with the prepared file (``_prepare_lock``),
  bytes and time, only while it still holds exactly the bytes whose SHA-256
  is ``expected`` (None: no index), checked under Git's lock, which no Git
  writer can complete a stage past; False changes nothing. The lock is held
  for the replacement alone."""
  index, _lock, _staged = _index_files(repo)
  lock = _take_index_lock(repo)
  replaced = False
  try:
    if _file_sha256(index) != expected:
      return False
    os.replace(lock, index)
    replaced = True
    return True
  finally:
    if not replaced:
      lock.unlink(missing_ok=True)


def _capture_journal(
  repo: Path, action: Literal["capture", "give_back"], served: str,
  data: bytes, replaces: bytes | None,
) -> dict:
  """The journal record of a capture (the branch moves from ``served`` to
  the carried commit, the journal's ``pre``, then the index is swapped for
  the snapshot's) or a give-back (the branch moves back, then the owner's
  index is swapped in again). ``data`` is the index swapped in, prepared
  in the private file first; ``replaces``, the one it replaces.

  ``phase`` is ``planned`` until the branch moved, then ``ref_moved``; the
  lock is taken only after that. Each is written durably before the step
  it allows. ``_settle_capture`` reads it at boot."""
  _index, lock, staged = _index_files(repo)
  return {
    "action": action, "phase": "planned", "served": served,
    "lock": str(lock), "staged": str(staged),
    "sha256": hashlib.sha256(data).hexdigest(),
    "replaces": None if replaces is None else hashlib.sha256(replaces).hexdigest(),
  }


def _settle_capture(repo: Path, local: str, journal: dict) -> None:
  """Boot: settle what a capture or give-back that died left
  (``_capture_journal``), before anything else reads the journal.

  Nothing is guessed. The branch must be at the served tip or the carried
  commit, or a newer writer owns it and boot stops. A stranded
  ``index.lock`` is removed only past the branch move and only when its
  bytes are the ones the record swaps in: it is the hard link the dead
  process took, and the rename never happened. A capture whose index was
  swapped in is carried, as when capture returns: its journal becomes that
  plain one, recovered as any carried checkout. Any other capture is
  undone: the branch moves back; it never touched the index. A give-back
  is finished as the give-back itself runs: the branch moves back, the
  journal says ``ref_moved`` before Git's lock is taken, and the owner's
  index goes back from the private file, proven by its bytes, only while
  the index is still the one the journal recorded (``_swap_index``); a
  stage completed meanwhile is kept and boot stops. Any other lock is
  another writer's: it stays, and boot stops when it needs it.
  """
  record = journal["capture"]
  carried, served, phase = journal["pre"], record["served"], record["phase"]
  index, lock, staged = _index_files(repo)
  if (record["lock"], record["staged"]) != (str(lock), str(staged)):
    raise BootTransactionError("Interrupted capture names other files; marker retained")
  tip = _rev(repo, local)
  if tip not in (served, carried):
    raise BootTransactionError("Interrupted capture's branch moved on; marker retained")
  if phase == "ref_moved" and _file_sha256(lock) == record["sha256"]:
    lock.unlink()
  current = _file_sha256(index)
  if record["action"] == "capture" and phase == "ref_moved" and current == record["sha256"]:
    if tip != carried or lock.exists():
      raise BootTransactionError("Interrupted capture's index is locked or moved; marker retained")
    _write_reconcile_pre(carried)
    staged.unlink(missing_ok=True)
    return
  if record["action"] == "give_back" and current == record["replaces"] != record["sha256"]:
    if lock.exists() or _file_sha256(staged) != record["sha256"]:
      raise BootTransactionError("Interrupted give-back cannot swap its index; marker retained")
    # As the give-back itself: the branch back first, then ``ref_moved``
    # journaled before the lock is taken, so a boot that dies holding it
    # leaves a lock the next boot proves is its own and removes.
    if tip == carried:
      _git("update-ref", f"refs/heads/{local}", served, carried, repo=repo)
      tip = served
    if phase != "ref_moved":
      _write_reconcile_pre(carried, capture={**record, "phase": "ref_moved"})
    if not _swap_index(repo, record["replaces"]):
      # A stage completed since the index was checked: it is kept.
      raise BootTransactionError("Interrupted give-back's index changed meanwhile; marker retained")
  if tip == carried:
    _git("update-ref", f"refs/heads/{local}", served, carried, repo=repo)
  staged.unlink(missing_ok=True)
  _clear_reconcile_pre()


def _release_dead_capture(repo: Path) -> None:
  """Boot, under the updater's lock, so no capture is running: remove the
  read lock a dead capture left (``_index_lock``) and the private file
  once no journal names it."""
  _index, lock, staged = _index_files(repo)
  with contextlib.suppress(FileNotFoundError):
    if lock.read_bytes() == _CAPTURE_READING:
      lock.unlink()
  staged.unlink(missing_ok=True)


def _sequencer_in_progress(repo: Path) -> bool:
  """Whether Git itself owns the checkout: a cherry-pick, revert, merge or
  rebase that stopped and was not finished or aborted, even once every
  conflict in it is resolved and staged."""
  names = ("CHERRY_PICK_HEAD", "REVERT_HEAD", "MERGE_HEAD", "sequencer", "rebase-merge", "rebase-apply")
  located = _git("rev-parse", *(arg for name in names for arg in ("--git-path", name)), repo=repo)
  return any((repo / path).exists() for path in located.stdout.splitlines())


def _tree_entries(repo: Path, rev: str) -> dict[str, tuple[str, str]]:
  entries = {}
  for entry in _git("ls-tree", "-r", "-z", "--full-tree", rev, repo=repo).stdout.split("\0"):
    if entry:
      meta, path = entry.split("\t", 1)
      mode, _kind, oid = meta.split()
      entries[path] = (mode, oid)
  return entries


def _index_entries(repo: Path) -> tuple[dict[str, tuple[str, str]], list[str]]:
  """The shared index's stage-0 entries, and the paths that are not plain
  entries: unmerged, or marked to skip their file (assume-unchanged,
  skip-worktree), whose edits Git does not even read."""
  entries, other = {}, []
  for entry in _git("ls-files", "--stage", "-z", repo=repo).stdout.split("\0"):
    if entry:
      meta, path = entry.split("\t", 1)
      mode, oid, stage = meta.split()
      if stage == "0":
        entries[path] = (mode, oid)
      else:
        other.append(path)
  other += [
    entry[2:] for entry in _git("ls-files", "-v", "-z", repo=repo).stdout.split("\0")
    if entry and entry[0] != "H"
  ]
  return entries, other


def _staged_outside(repo: Path, head: str, tree: str, index: bytes | None) -> list[str]:
  """Paths whose staged version ``tree`` would not keep: one that is neither
  the committed version nor the file on disk, a staged deletion included, or
  an entry that is not plain (``_index_entries``).

  The staged versions are the tree Git writes from ``index`` (the shared
  index's bytes), which leaves out exactly the intent-to-add entries
  (``git add -N``): they hold no version of their own.
  """
  _entries, other = _index_entries(repo)
  if other:
    return sorted(other)
  with tempfile.TemporaryDirectory(prefix="mobius-staged-") as tmp:
    copy = Path(tmp, "index")
    if index is not None:
      copy.write_bytes(index)
    staged = app_git._run_with_index(
      repo, copy, "-c", "core.splitIndex=false", "write-tree",
    ).stdout.strip()
  staged_entries = _tree_entries(repo, staged)
  committed, kept = _tree_entries(repo, head), _tree_entries(repo, tree)
  return sorted(
    path for path in {*staged_entries, *committed}
    if staged_entries.get(path) not in (committed.get(path), kept.get(path))
  )


@dataclass(frozen=True)
class _Capture:
  """The working tree carried by ``_capture_working_tree``, and the shared
  index file as it was, which ``_give_back`` puts back byte for byte."""

  carried: _Carried
  # The index file's bytes and modification time (``_index_file``).
  index: tuple[bytes, int] | None


def _capture_working_tree(repo: Path, local: str, *, tree: str | None = None) -> _Capture:
  """Carry the working tree onto ``local`` as exactly the tree the preview
  read, or refuse before anything moves.

  Refused while Git itself owns the checkout (``_sequencer_in_progress``).
  The tree is ``source_status.working_tree_snapshot``'s; ignored files stay
  where they are. A nested checkout with no commit, which that snapshot can
  only leave out and no saved set could hold, is refused
  (``local_changes_nested_checkout``) before anything moves. ``tree``,
  when given, is the one the owner read; any other is ``version_changed``.
  A staged version that tree would not keep is refused too
  (``_staged_outside``). All of that is read under Git's index lock.
  Only then, with the lock released, is ``local`` moved, compare-and-swap,
  to the transient ``working-tree`` commit ``_restore_working_edits`` and
  boot recovery unwind; the snapshot's own index then replaces the shared
  one if that still holds exactly what was read (``_swap_index``). The
  journal names the served tip and each step before it is taken
  (``_capture_journal``), so boot settles a capture that dies at any point.
  ``git add`` never runs on the shared index, and the file the owner had,
  with its time, is kept for ``_give_back``.
  """
  from app import source_status  # not a boot module, unlike this one

  if _sequencer_in_progress(repo):
    raise PlatformUpdateError("local_changes_unfinished_merge")
  served = _rev(repo, local)
  objects = Path(_git("rev-parse", "--git-path", "objects", repo=repo).stdout.strip())
  with _index_lock(repo):
    original = _index_file(repo)
    with source_status.working_tree_snapshot(
      repo, objects_into=objects if objects.is_absolute() else repo / objects,
    ) as snapshot:
      if snapshot is None:
        raise PlatformUpdateError("local_changes_unreadable")
      if snapshot.left_out:
        # Git cannot save a nested checkout with no commit, and nothing
        # carries it past this point: refused before anything moves.
        raise PlatformUpdateError("local_changes_nested_checkout")
      if tree is not None and snapshot.tree != tree:
        raise PlatformUpdateError("version_changed")
      if _staged_outside(repo, served, snapshot.tree, original and original[0]):
        raise PlatformUpdateError("local_changes_staged_version")
      if snapshot.tree == _commit_tree_oid(repo, served):
        return _Capture(_Carried(served=served, pre=served, working=None), original)
      captured = (snapshot.index.read_bytes(), snapshot.index.stat().st_mtime_ns)
      pre = app_git._run(
        repo, "commit-tree", snapshot.tree, "-p", served, "-m",
        app_git.overlay_message(
          "platform: working edits carried across update",
          unit=app_git.OVERLAY_WORKING_UNIT, disposition="wip",
        ),
      ).stdout.strip()
  _index, _lock, staged = _index_files(repo)
  record = _capture_journal(repo, "capture", served, captured[0], original and original[0])
  try:
    _prepare_lock(staged, *captured)
    _write_reconcile_pre(pre, capture=record)
    _git("update-ref", f"refs/heads/{local}", pre, served, repo=repo)
    _write_reconcile_pre(pre, capture={**record, "phase": "ref_moved"})
    if not _swap_index(repo, record["replaces"]):
      raise PlatformUpdateError("local_changes_busy")  # staged meanwhile
  except BaseException:
    if _rev(repo, local) == pre:
      _git("update-ref", f"refs/heads/{local}", served, pre, repo=repo, check=False)
    staged.unlink(missing_ok=True)
    _clear_reconcile_pre()
    raise
  # Carried: from here the journal is the plain one of a carried checkout.
  _write_reconcile_pre(pre)
  staged.unlink(missing_ok=True)
  return _Capture(_Carried(served=served, pre=pre, working=pre), original)


def _give_back(repo: Path, local: str, capture: _Capture) -> None:
  """Put the checkout back as ``_capture_working_tree`` found it once nothing
  was installed: ``local`` at the served tip and the very index file the
  owner had, staging and all, with its own modification time: Git trusts
  an entry recorded before the index's time, so a newer time would hide a
  rewrite made in the old index's tick from the next read.

  Only while ``local`` is still at the carried commit, no journal of a moved
  checkout is open, and the index holds exactly that commit's tree; anything
  else is newer work, around which the carried commit is unwound instead
  (``_restore_working_edits``), keeping every file. The branch moves back
  first, compare-and-swap and without Git's index lock; the index file is
  then swapped only if it is still the one just checked. The journal names
  both steps first (``_capture_journal``), so boot finishes a give-back
  that dies between them.
  """
  carried = capture.carried
  if carried.working is None:
    return
  # The capture's own journal: no checkout moved.
  own = _read_reconcile_journal() == {"pre": carried.pre, "tip": None}
  shared = _index_file(repo)
  if (
    capture.index is not None and shared is not None
    and (own or not RECONCILE_PRE_FLAG.exists())
    and _rev(repo, local) == carried.pre and not _head_detached(repo)
    and _index_entries(repo) == (_tree_entries(repo, carried.pre), [])
  ):
    _index, _lock, staged = _index_files(repo)
    record = _capture_journal(repo, "give_back", carried.served, capture.index[0], shared[0])
    _prepare_lock(staged, *capture.index)
    _write_reconcile_pre(carried.pre, capture=record)
    moved = _git(
      "update-ref", f"refs/heads/{local}", carried.served, carried.pre,
      repo=repo, check=False,
    ).returncode == 0
    if moved:
      _write_reconcile_pre(carried.pre, capture={**record, "phase": "ref_moved"})
      # Staged meanwhile, the newer index stays: it holds every carried file.
      with contextlib.suppress(PlatformUpdateError):
        _swap_index(repo, record["replaces"])
    staged.unlink(missing_ok=True)
    _clear_reconcile_pre()
    if moved:
      return
  elif own:
    _clear_reconcile_pre()
  _restore_working_edits(repo, local)


def _activation_after(
  repo: Path, head: str | None, release: str | None,
) -> PlatformActivationImpact | None:
  """What the finished change still owes, or None (read as "restart") when
  that cannot be recorded: the change itself is done and must not read as
  failed."""
  try:
    return _record_update_activation(repo, head, release, read_host=True)
  except Exception:
    log.warning("platform: could not record what the change owes", exc_info=True)
    return None


def _saved_refs(repo: Path) -> list[tuple[str, str]]:
  """``(name, commit)`` of every saved set, newest first. Hand-made refs and
  other set-aside refs are not saved sets."""
  listed = _git(
    "for-each-ref", "--sort=-refname", "--format=%(refname) %(objectname)",
    f"{_SAVED_PREFIX}*", repo=repo, check=False,
  ).stdout.split("\n")
  found = []
  for line in listed:
    ref, _, commit = line.partition(" ")
    name = ref.removeprefix(f"{_SET_ASIDE_PREFIX}/")
    if _SAVED_NAME.fullmatch(name) and commit:
      found.append((name, commit))
  return found


def _saved_commit(repo: Path, name: str) -> str:
  commit = _rev(repo, f"{_SET_ASIDE_PREFIX}/{name}") if _SAVED_NAME.fullmatch(name) else ""
  if not commit:
    raise PlatformUpdateError("saved_changes_missing")
  return commit


def _saved_base(repo: Path, name: str, saved: str) -> str | None:
  """The official commit a saved set was made on, from its name."""
  short = _SAVED_NAME.fullmatch(name).group(3)
  listed = _git("rev-parse", f"--disambiguate={short}", repo=repo, check=False).stdout.split()
  found = [oid for oid in listed if _rev(repo, oid) == oid and _is_ancestor(repo, oid, saved)]
  return found[0] if len(found) == 1 else None


def _save_carried_changes(
  repo: Path, carried: _Carried, *, tree: str, channel: str, installed: str,
) -> tuple[str, str]:
  """Keep the carried local changes under a new saved ref: ``(ref, commit)``.

  The commit is the branch tip, plus one labelled commit of the uncommitted
  files when there are any. Its tree must be ``tree``, the working tree the
  owner read, or nothing is kept: a file written since would be removed
  without being saved.
  """
  if _commit_tree_oid(repo, carried.pre) != tree:
    raise PlatformUpdateError("version_changed")
  saved = carried.served
  if carried.working:
    saved = app_git._run(
      repo, "commit-tree", tree, "-p", carried.served, "-m",
      app_git.overlay_message(
        SAVED_UNCOMMITTED_SUBJECT, unit=SAVED_UNCOMMITTED_UNIT, disposition="local-only",
      ),
    ).stdout.strip()
  stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
  ref = f"{_SAVED_PREFIX}{stamp}-{channel}-{installed[:8]}"
  # An empty old value creates the ref only if it does not exist yet.
  _git("update-ref", ref, saved, "", repo=repo)
  if _commit_tree_oid(repo, ref) != tree:
    _git("update-ref", "-d", ref, saved, repo=repo, check=False)
    raise PlatformUpdateError("version_changed")
  return ref, saved


def _settle_failed_transition(repo: Path, pre: str) -> bool:
  """After an exception past the carry: clear the checkout journal when the
  served tree is provably back at ``pre``. False leaves it for boot recovery,
  as a failed update pass does (``_reconcile_pass``)."""
  _abort_interrupted(repo)
  _remove_resolver_copy(repo, _overlay_candidate_path(repo))
  marked_pre, marked_tip = _read_reconcile_pre()
  if marked_pre == pre and (
    marked_tip is None or _checkout_matches_transition_target(repo, pre, marked_tip)
  ):
    _clear_reconcile_pre()
  return not RECONCILE_PRE_FLAG.exists()


def return_to_release(
  repo: Path = PLATFORM_REPO, *, head: str, comparison: str, tree: str,
) -> ReturnResult:
  """Save the local changes, then run the official commit they were made on.

  ``head``, ``comparison`` and ``tree`` are the summary the owner read
  (``platform_version.version_view``); anything that moved since refuses.
  Nothing is removed until the saved ref exists and holds exactly ``tree``.
  The changes are the tree the preview read, by the preview's own rules
  (``_capture_working_tree``), and no branch, HEAD or index moves before that
  is checked. The install is ``_finalize_update`` onto the installed commit,
  so it gets the startup check, the frontend rebuild and the rollback of an
  update; a failure before the new checkout is proven puts the branch and
  the index file back exactly, keeps every file, and drops the saved ref
  again. Ignored files stay. A nested checkout with no commit is refused
  first (``_capture_working_tree``).

  It never installs anything newer: Update offers that afterwards. On Stable
  it is refused while the running code is newer than the newest release,
  which would mean older code on a newer database.
  """
  with _local_changes_lock(repo):
    baseline = release_baseline(repo)
    installed = baseline.installed_sha
    if not installed or baseline.channel is None:
      raise PlatformUpdateError("return_unavailable")
    if baseline.waiting == "installed_not_in_release":
      raise PlatformUpdateError("return_stable_newer")
    if len(_saved_refs(repo)) >= SAVED_CHANGES_LIMIT:
      raise PlatformUpdateError("saved_changes_full")
    if _rev(repo, "HEAD") != head or installed != comparison:
      raise PlatformUpdateError("version_changed")
    if head == installed and tree == _commit_tree_oid(repo, installed):
      raise PlatformUpdateError("return_nothing_to_save")
    local = _local_branch(repo)
    try:
      capture = _capture_working_tree(repo, local, tree=tree)
    except PlatformUpdateError:
      raise
    except Exception as exc:
      log.warning("platform: saving local changes stopped: %r", exc)
      raise PlatformUpdateError("local_changes_checkout_refused") from exc
    carried = capture.carried
    try:
      ref, saved = _save_carried_changes(
        repo, carried, tree=tree, channel=baseline.channel, installed=installed,
      )
    except BaseException as exc:
      # Nothing moved yet: put the branch and the index back as they were.
      _give_back(repo, local, capture)
      if isinstance(exc, PlatformUpdateError) or not isinstance(exc, Exception):
        raise
      log.warning("platform: saving local changes stopped: %r", exc)
      raise PlatformUpdateError("local_changes_checkout_refused") from exc

    def give_back(code: str) -> PlatformUpdateError:
      # The checkout is back at the carried tip: put the branch and the index
      # back and drop the saved set nobody needs.
      _give_back(repo, local, capture)
      _git("update-ref", "-d", ref, saved, repo=repo, check=False)
      return PlatformUpdateError(code)

    try:
      result = _finalize_update(
        repo, local, pre=carried.pre, tip=installed, target=installed,
        release=installed, progress=None,
        reconciliation=app_git.ReconciliationReceipt(), overlay={"mode": "net"},
      )
    except Exception as exc:
      log.warning("platform: return to %s stopped: %r", _short(installed), exc)
      if _settle_failed_transition(repo, carried.pre) and _rev(repo, local) == carried.pre:
        raise give_back("local_changes_checkout_refused") from exc
      raise PlatformUpdateError("return_incomplete") from exc
    if result.status == "rolled_back":
      log.warning("platform: return to %s rolled back: %s", _short(installed), result.error)
      # Nothing was updated, so Settings has no failed update to repair.
      ROLLED_BACK_FLAG.unlink(missing_ok=True)
      raise give_back("return_rolled_back")
    if result.status != "updated":
      raise PlatformUpdateError("return_incomplete")
    return ReturnResult(
      saved=ref.removeprefix(f"{_SET_ASIDE_PREFIX}/"),
      activation=_activation_after(repo, installed, installed),
    )


def _saved_units(
  repo: Path, saved: str, target: str, merged: app_git.MergeResult, conflicts: list[str],
) -> list[SavedUnit]:
  """Each unit of a saved set, and what merging it onto ``target`` does with it."""
  units = [unit for unit in app_git.overlay_units(repo, saved, target) if unit.paths]
  paths = sorted({path for unit in units for path in unit.paths})
  ours = app_git._path_entries(
    repo, merged.merged_tree_oid or merged.local_oid or saved, paths,
  )
  theirs = app_git._path_entries(repo, target, paths)
  conflicted = set(conflicts)
  return [
    SavedUnit(
      subject=unit.subject, disposition=unit.disposition, files=len(unit.paths),
      state=(
        "conflict" if conflicted.intersection(unit.paths)
        else "included" if all(ours.get(path) == theirs.get(path) for path in unit.paths)
        else "restore"
      ),
    )
    for unit in units
  ]


def _restore_plan(
  repo: Path, saved: str, carried: _Carried,
) -> tuple[app_git.MergeResult, list[SavedUnit], list[str]]:
  """What restoring ``saved`` onto ``carried`` does: the merge onto the
  committed tip, each unit's fate, and the paths that stop at a conflict.

  The one plan the preview shows and Restore runs. Restore merges the saved
  set onto the committed tip, then the carried uncommitted edits onto that
  (``_merged_candidate``), so both merges are planned here: an uncommitted
  edit of a line the saved set changed is a conflict before Restore is
  pressed. Writes Git objects only.
  """
  target = carried.served
  merged = _final_tree_merge(repo, saved, target)
  conflicts = list(merged.conflict_paths)
  if merged.status != "conflict" and merged.merged_tree_oid and carried.working:
    tip = _net_overlay_commit(repo, target, merged.merged_tree_oid, saved)
    working = app_git.merge_refs(repo, carried.pre, tip, merge_base=target)
    if working.status == "conflict":
      conflicts = list(working.conflict_paths)
  return merged, _saved_units(repo, saved, target, merged, conflicts), conflicts


def _describe_saved(repo: Path, name: str, saved: str, carried: _Carried) -> SavedChangeSet:
  stamp, channel, _short_base = _SAVED_NAME.fullmatch(name).groups()
  base = _saved_base(repo, name, saved)
  files = insertions = deletions = 0
  if base:
    for line in _git("diff", "--numstat", base, saved, repo=repo).stdout.splitlines():
      added, removed, _path = line.split("\t", 2)
      files += 1
      insertions += int(added) if added.isdigit() else 0
      deletions += int(removed) if removed.isdigit() else 0
  _merged, units, conflicts = _restore_plan(repo, saved, carried)
  included = sum(unit["state"] == "included" for unit in units)
  return SavedChangeSet(
    name=name,
    saved_at=datetime.strptime(stamp, "%Y%m%dT%H%M%S%fZ").replace(
      tzinfo=timezone.utc,
    ).isoformat(timespec="seconds"),
    channel=channel, base_sha=base, sha=saved,
    files=files, insertions=insertions, deletions=deletions, units=units,
    status=(
      "included" if included == len(units) else "partly" if included else "ready"
    ),
    included=included,
    conflict_paths=conflicts,
  )


def saved_change_sets(repo: Path = PLATFORM_REPO) -> list[SavedChangeSet]:
  """Every saved set, newest first, with what restoring it onto the checkout
  as it is now, uncommitted edits included, would do (``_restore_plan``).
  A read: the working tree is the preview's snapshot, and the merges it
  plans write no object to the repository (``app_git.quarantined_objects``).
  The answer is kept for the same commit, sets, evidence and working tree."""
  from app import source_status  # not a boot module, unlike this one

  head = _rev(repo, "HEAD")
  refs = _saved_refs(repo)
  if not head or not refs:
    return []
  with app_git.quarantined_objects(repo) as store:
    with source_status.working_tree_snapshot(repo, objects_into=store) as snapshot:
      if snapshot is None:
        raise PlatformUpdateError("local_changes_unreadable")
      key = (str(repo), head, tuple(refs), _plan_evidence(repo), snapshot.tree)
      if key not in _saved_preview_cache:
        pre = head
        if snapshot.tree != _commit_tree_oid(repo, head):
          pre = app_git._run(repo, "commit-tree", snapshot.tree, "-p", head, "-m", "preview").stdout.strip()
        carried = _Carried(served=head, pre=pre, working=pre if pre != head else None)
        described = [_describe_saved(repo, name, saved, carried) for name, saved in refs]
        _saved_preview_cache.clear()
        _saved_preview_cache[key] = described
  return _saved_preview_cache[key]


def saved_change_count(repo: Path = PLATFORM_REPO) -> int:
  return len(_saved_refs(repo))


def saved_change_diff(name: str, repo: Path = PLATFORM_REPO) -> dict:
  """One saved set as a file list and one bounded diff from where it was made."""
  saved = _saved_commit(repo, name)
  base = _saved_base(repo, name, saved) or _git(
    "merge-base", saved, "HEAD", repo=repo,
  ).stdout.strip()
  diff, truncated = _preview_diff(repo, base, saved)
  return {
    "name": name, "base_sha": base, "files": _preview_files(repo, base, saved),
    "files_truncated": False, "diff": diff or "", "diff_truncated": truncated,
  }


def restore_saved_changes(name: str, repo: Path = PLATFORM_REPO) -> RestoreResult:
  """Put a saved set back on top of the running code, which stays installed.

  Like an update's merge, with the saved set as the local side: its units
  come back as labelled commits on the served tip, and pull requests that
  merged since it was saved retire their unchanged copies
  (``app_git.set_aside_merged_work``, never ``owner-choice:local``). Live
  uncommitted edits are carried and come back uncommitted. The upstream
  marker does not move. A conflict parks for the update resolver with
  ``restore`` in its record (``_finish_parked_restore``). The saved set is
  kept either way, until the owner deletes it. The plan is the preview's
  (``_restore_plan``), and whenever the checkout ends where it started
  (nothing to add, a parked conflict, a refusal) its branch and index file
  are put back exactly (``_give_back``).
  """
  with _local_changes_lock(repo):
    saved = _saved_commit(repo, name)
    local = _local_branch(repo)
    try:
      capture = _capture_working_tree(repo, local)
    except PlatformUpdateError:
      raise
    except Exception as exc:
      log.warning("platform: restoring %s stopped: %r", name, exc)
      raise PlatformUpdateError("local_changes_checkout_refused") from exc
    carried = capture.carried
    try:
      outcome = _restore_onto_served(repo, local, name, saved, carried)
    finally:
      if _rev(repo, local) == carried.pre:
        _give_back(repo, local, capture)
      else:
        _restore_working_edits(repo, local)
    if outcome["state"] == "restored":
      # What the checkout holds once the carried edits are unwound.
      outcome["activation"] = _activation_after(
        repo, _rev(repo, local), recorded_upstream_sha(repo),
      )
    return outcome


def _restore_onto_served(
  repo: Path, local: str, name: str, saved: str, carried: _Carried,
) -> RestoreResult:
  target = carried.served
  try:
    merged, units, _conflicts = _restore_plan(repo, saved, carried)
    counts = {
      "restored": sum(unit["state"] != "included" for unit in units),
      "included": sum(unit["state"] == "included" for unit in units),
    }
    if merged.status == "clean" and merged.merged_tree_oid == _commit_tree_oid(repo, target):
      _clear_reconcile_pre()
      return RestoreResult(state="included", conflict_paths=[], activation=None, **counts)
    outcome = _merged_candidate(
      repo, carried, target, merged, right=target,
      base=merged.merge_base_oid or _git("merge-base", saved, target, repo=repo).stdout.strip(),
      reconciliation=merged.reconciliation, source=saved,
    )
    if isinstance(outcome, ReconcileResult):
      _write_conflict_flag(target, outcome.conflict_paths, overlay={
        **(outcome.overlay or {}), "restore": name, "saved": saved, "live": target,
      })
      return RestoreResult(
        state="conflict", conflict_paths=outcome.conflict_paths, activation=None, **counts,
      )
    result = _finalize_update(
      repo, local, pre=carried.pre, tip=outcome.tip, target=target, release=None,
      progress=None, reconciliation=outcome.reconciliation, overlay=None,
    )
  except Exception as exc:
    log.warning("platform: restoring %s stopped: %r", name, exc)
    CONFLICT_FLAG.unlink(missing_ok=True)
    if _settle_failed_transition(repo, carried.pre) and _rev(repo, local) == carried.pre:
      raise PlatformUpdateError("local_changes_checkout_refused") from exc
    raise PlatformUpdateError("restore_incomplete") from exc
  if result.status == "rolled_back":
    log.warning("platform: restoring %s rolled back: %s", name, result.error)
    ROLLED_BACK_FLAG.unlink(missing_ok=True)
    raise PlatformUpdateError("restore_rolled_back")
  if result.status != "updated":
    raise PlatformUpdateError("restore_incomplete")
  return RestoreResult(state="restored", conflict_paths=[], activation=None, **counts)


def _finish_parked_restore(
  repo: Path, flag: dict, parked: dict, answer: str,
  keep_candidate: Callable[[], None],
  progress: Callable[[PlatformUpdatePhase], None] | None,
) -> tuple[str, str | None]:
  """Finish a parked restore on the live checkout, with the answer read
  under the caller's lock (``_continue_parked_resolution``).

  The answer, labelled with the saved set's units, is merged onto whatever
  is served now exactly as the restore merged the saved set: live commits
  made since it parked stay, live edits come back uncommitted, and nothing
  installs a release or moves the upstream marker.

  It reads the live checkout as Return and Restore do
  (``_capture_working_tree``), or refuses before anything moves; a refused
  finish stays parked, to finish or cancel later.
  """
  if RECONCILE_PRE_FLAG.exists():
    raise PlatformUpdateError("local_changes_recovery_owed")
  # Main never moves to a commit the owner did not put on it, and the answer
  # lands on main only, never on a work branch checked out since it parked.
  require_update_branch(repo)
  if _head_detached(repo):
    raise PlatformUpdateError("platform_source_off_main")
  local = _local_branch(repo)
  live = str(parked.get("live") or parked.get("served") or "")
  if parked.get("stage") == "working":
    committed = str(parked.get("right") or "")
    resolved_working = (
      _working_overlay_commit(repo, committed, answer), str(parked.get("pre")),
    )
  else:
    committed = _net_overlay_commit(repo, live, answer, str(parked.get("saved") or ""))
    resolved_working = None
  capture = _capture_working_tree(repo, local)
  carried = capture.carried
  try:
    keep_candidate()  # A fresh conflict re-parks the candidate.
    merged = replace(
      app_git.merge_refs(repo, committed, carried.served, merge_base=live),
      local_oid=committed,
    )
    outcome = _merged_candidate(
      repo, carried, carried.served, merged, right=carried.served, base=live,
      reconciliation=app_git.ReconciliationReceipt(),
      resolved_working=resolved_working, source=committed,
    )
    if isinstance(outcome, ReconcileResult):
      _write_conflict_flag(
        carried.served, outcome.conflict_paths, flag.get("chat_id"),
        overlay={
          **(outcome.overlay or {}), "restore": parked["restore"],
          "saved": committed, "live": carried.served,
        },
      )
      return outcome.status, None
    result = _finalize_update(
      repo, local, pre=carried.pre, tip=outcome.tip, target=carried.served,
      release=None, progress=progress, reconciliation=outcome.reconciliation,
      overlay=None, keep_candidate=keep_candidate,
    )
  finally:
    if _rev(repo, local) == carried.pre:
      _give_back(repo, local, capture)
    else:
      _restore_working_edits(repo, local)
  if result.status == "rolled_back":
    # Nothing was updated, so Settings has no failed update to repair; the
    # saved set is kept to restore again.
    ROLLED_BACK_FLAG.unlink(missing_ok=True)
  if result.status != "updated":
    return result.status, result.error
  release = recorded_upstream_sha(repo)
  if flag.get("chat_id"):
    _atomic_write_text(_completed_resolver_path(repo), json.dumps({
      "target": release, "chat_id": flag["chat_id"],
    }))
  _record_update_activation(repo, _rev(repo, local), release)
  return result.status, None


def delete_saved_changes(name: str, repo: Path = PLATFORM_REPO) -> None:
  """Delete one saved set for good. Refused while a restore of it is parked."""
  with contextlib.ExitStack() as held:
    try:
      held.enter_context(_reconcile_flock(blocking=False))
    except PlatformUpdateError as exc:
      raise PlatformUpdateError("local_changes_busy") from exc
    saved = _saved_commit(repo, name)
    if ((_read_conflict_flag() or {}).get("overlay") or {}).get("restore") == name:
      raise PlatformUpdateError("saved_changes_in_use")
    _git("update-ref", "-d", f"{_SET_ASIDE_PREFIX}/{name}", saved, repo=repo)


_UPDATE_STALL_HOURS = 6.0
STALL_NOTIFIED_PATH = Path("/data/.platform-stall-notified")


def _update_stall_hours() -> float:
  try:
    hours = float(os.environ.get("MOBIUS_UPDATE_STALL_HOURS", _UPDATE_STALL_HOURS))
  except ValueError:
    return _UPDATE_STALL_HOURS
  return hours if hours > 0 else _UPDATE_STALL_HOURS


def _mtime(path: Path) -> float | None:
  try:
    return path.stat().st_mtime
  except OSError:
    return None


def update_progress_signals(repo: Path = PLATFORM_REPO) -> dict[str, float | None]:
  """When the unfinished update last moved, from files alone (epoch seconds).

  ``parked_at``: the first park for this target (the flag's own time for a
  flag written before that was recorded), which identifies the stall
  episode; it is never later than the flag, so it is no progress signal of
  its own. ``worktree_changed_at``: the
  newest of the candidate worktree's index (the resolver staged an answer)
  and the flag (the updater re-parked or rebound it). ``prepared_at``: the
  prepared update record, and ``activation_marked_at``: the activation
  marker, for ``finish``.
  """
  flag_mtime = _mtime(CONFLICT_FLAG)
  overlay = ((_read_conflict_flag() or {}).get("overlay") or {}) if flag_mtime else {}
  parked_at = flag_mtime
  try:
    parked_at = datetime.fromisoformat(str(overlay["parked_at"])).timestamp()
  except (KeyError, ValueError):
    pass
  changed = [flag_mtime]
  worktree = overlay.get("worktree")
  if worktree and Path(worktree).is_dir():
    index = _git("rev-parse", "--git-path", "index", repo=Path(worktree), check=False).stdout.strip()
    if index:
      changed.append(_mtime(Path(worktree) / index))
  known = [value for value in changed if value is not None]
  return {
    "parked_at": parked_at,
    "worktree_changed_at": max(known) if known else None,
    "prepared_at": _mtime(PREPARED_UPDATE_PATH),
    "activation_marked_at": _mtime(RESTART_NEEDED_FLAG),
  }


def _naive_utc_timestamp(value: datetime | None) -> float | None:
  if value is None:
    return None
  return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


def _bound_resolver_chat(db: Session, flag: dict):
  """The live owner chat the conflict flag binds as this update's resolver."""
  from app import models

  chat_id = flag.get("chat_id")
  if not chat_id:
    return None
  return (
    db.query(models.Chat)
    .filter(
      models.Chat.id == chat_id, models.Chat.deleted_at.is_(None),
      models.Chat.created_by_app_id.is_(None),
    )
    .first()
  )


def _resolver_is_busy(db: Session, chat) -> bool:
  """Whether the resolver chat is running or waiting on an owner answer."""
  from app import questions
  from app.run_state import running_chat_ids

  return bool(
    chat.pending_question_id or questions.is_waiting(chat.id)
    or chat.id in running_chat_ids(db, [chat.id])
  )


def _remaining_conflict_paths(flag: dict) -> list[str]:
  """Files the parked update still has unresolved: the candidate's unmerged
  paths, or the flag's recorded ones when there is no candidate."""
  worktree = (flag.get("overlay") or {}).get("worktree")
  if worktree and Path(worktree).is_dir():
    return _unmerged_paths(Path(worktree))
  return list(flag.get("paths") or [])


def detect_update_stall(
  db: Session,
  pending: UnfinishedUpdate | None,
  *,
  blocker: PackageGap | None = None,
  repo: Path = PLATFORM_REPO,
  now: float | None = None,
) -> StalledUpdate | None:
  """Whether nothing is moving ``pending`` forward.

  A parked update stalls once its resolver chat is idle (not running and not
  waiting on an owner answer), or missing, and neither the candidate, the
  flag nor that chat has changed for ``MOBIUS_UPDATE_STALL_HOURS`` (6).
  A finish stalls at once when its restart is refused (``restart_blocker``),
  since the time its record was written: the prepared update, or the
  activation marker a marker-only finish comes from. It does not while a
  container replacement bound to it is under way: that replacement is the
  progress, and the new image is what closes the gap.
  """
  if not pending:
    return None
  now = time.time() if now is None else now
  signals = update_progress_signals(repo)
  cancel = ["cancel"] if pending["cancellable"] else []
  if pending["stage"] == "finish" and blocker and blocker["blocking"]:
    if (read_prepared_update() or {}).get("operation"):
      return None
    # The episode must not depend on ``now``: each supervisor pass would then
    # start, and notify, a new one.
    recorded = signals["prepared_at"] or signals["activation_marked_at"]
    since = recorded or now
    return StalledUpdate(
      since=datetime.fromtimestamp(since, timezone.utc).isoformat(timespec="seconds"),
      idle_hours=round((now - since) / 3600, 1), reason="restart_blocked",
      resolver_chat_id=None, remaining_paths=[], actions=cancel,
      episode=hashlib.sha256(
        f"{pending['target_sha']}|restart_blocked|{recorded or ''}".encode(),
      ).hexdigest()[:16],
    )
  if pending["stage"] != "resolve":
    return None
  flag = _read_conflict_flag() or {}
  chat = _bound_resolver_chat(db, flag)
  if chat is not None and _resolver_is_busy(db, chat):
    return None
  moved = [
    signals["worktree_changed_at"],
    _naive_utc_timestamp(chat.updated_at) if chat is not None else None,
  ]
  last = max((value for value in moved if value is not None), default=now)
  if now - last < _update_stall_hours() * 3600:
    return None
  remaining = _remaining_conflict_paths(flag)
  return StalledUpdate(
    since=datetime.fromtimestamp(last, timezone.utc).isoformat(timespec="seconds"),
    idle_hours=round((now - last) / 3600, 1),
    reason="resolver_idle" if chat is not None else "resolver_missing",
    resolver_chat_id=chat.id if chat is not None else None,
    remaining_paths=remaining,
    actions=["resume", *(["retry"] if cancel else []), *cancel],
    episode=hashlib.sha256(
      f"{pending['target_sha']}|{signals['parked_at']}|{last}".encode(),
    ).hexdigest()[:16],
  )


def with_update_stall(db: Session, status: PlatformStatus) -> PlatformStatus:
  """``status`` with ``unfinished_update.stalled`` set when it has stalled."""
  pending = status.get("unfinished_update")
  stalled = detect_update_stall(db, pending, blocker=status.get("restart_blocker"))
  if pending and stalled:
    status["unfinished_update"] = {**pending, "stalled": stalled}
  return status


async def notify_update_stall_once(session_factory, repo: Path = PLATFORM_REPO) -> str | None:
  """Tell the owner once per stall episode; returns the notification id sent.

  The id is derived from the episode, so a retry after a lost write cannot
  duplicate it. The episode is recorded only after its bell row exists, so a
  failed push is retried next pass, and a dismissed one is not repeated.
  """
  from app import models, push

  def detect() -> tuple[UnfinishedUpdate | None, StalledUpdate | None]:
    with session_factory() as db:
      pending = unfinished_update(repo)
      blocker = restart_blocker(repo) if pending and pending["stage"] == "finish" else None
      return pending, detect_update_stall(db, pending, blocker=blocker, repo=repo)

  pending, stalled = await asyncio.to_thread(detect)
  pending_action = pending["action"] if pending else None
  if stalled is None or _read_text(STALL_NOTIFIED_PATH) == stalled["episode"]:
    return None
  if stalled["reason"] == "restart_blocked" and await _container_replacement_active():
    # Settings shows no pause then either: the new image closes the gap.
    return None
  notification_id = f"platform-stall-{stalled['episode']}"
  chat_id = stalled["resolver_chat_id"]
  body = {
    "resolver_idle": (
      "Its resolver chat stopped before finishing. Open it to continue, or "
      "resume, retry or cancel the update from Settings."
    ),
    "resolver_missing": "No chat is resolving it. Open Settings to resume, retry or cancel it.",
    "restart_blocked": (
      "It needs a new container: this one lacks Python packages it declares. "
      "Open Settings and choose Finish update to replace the container."
      if pending_action == "replace" else
      "Möbius cannot restart to finish it. Open Settings to see what is missing."
    ),
  }[stalled["reason"]]
  with session_factory() as db:
    owner = db.query(models.Owner.id).first()
    if owner is None:
      return None
    await push.notify_owner_async(
      db, owner[0], title="Platform update paused", body=body,
      source_type="platform_stall", notification_id=notification_id,
      target=f"/shell/?chat={chat_id}" if chat_id else "/shell/?settings",
    )
  with session_factory() as db:
    delivered = db.query(models.Notification.id).filter(
      models.Notification.id == notification_id,
    ).first() is not None
  if not delivered:
    return None
  _atomic_write_text(STALL_NOTIFIED_PATH, stalled["episode"])
  return notification_id


async def _container_replacement_active() -> bool:
  """Whether a container replacement is under way, bound to this update or
  not; an unreadable status counts as none, so a real stall still notifies."""
  from app import deployment_control

  try:
    status = await deployment_control.read_rebuild_status()
  except Exception:  # noqa: BLE001 - any controller failure reads as "none"
    log.warning("platform update watch could not read the rebuild status", exc_info=True)
    return False
  return status.get("state") in deployment_control._ACTIVE_STATES


def _read_text(path: Path) -> str | None:
  try:
    return path.read_text(encoding="utf-8").strip()
  except OSError:
    return None


def park_update_for_agent(
  *,
  plan_id: str,
  current_sha: str,
  target_sha: str,
  image_digest: str | None = None,
  repo: Path = PLATFORM_REPO,
) -> UnfinishedUpdate:
  """Hand a reviewed update that overlaps local changes to an agent on a
  frozen copy.

  The update is parked in the isolated candidate (see ``_park_for_repair``)
  so the agent never edits the live checkout, and it stays the one update to
  finish until the resolver continues it or abandons it.
  """
  with _reconcile_flock():
    _validate_update_plan(
      repo, plan_id=plan_id, current_sha=current_sha,
      target_sha=target_sha, image_digest=image_digest,
    )
    if not unfinished_update(repo):
      _park_for_repair(repo, target_sha, image_digest)
    pending = unfinished_update(repo)
    if not pending or pending["target_sha"] != target_sha:
      raise PlatformUpdateError("update_plan_stale")
    return pending


# Status is polled; the summary walks local history, so it is recomputed only
# when the local tip, the installed release, the checked target, or the
# evidence a reviewed plan is bound to (``_plan_evidence``) moves.
_overlay_summary_cache: dict[tuple, dict | None] = {}
_OVERLAY_SUMMARY_MISS = object()
_LARGE_OVERLAY_FILES = 100
_LARGE_OVERLAY_LINES = 5000
_OVERLAY_SUMMARY_UNITS = 20


def local_overlay_summary(
  repo: Path = PLATFORM_REPO, *, local: str | None = None, target: str | None = None,
) -> dict | None:
  """Size of the local platform overlay against the installed release.

  ``units`` lists the largest local units; ``retirable`` counts the files an
  update to ``target`` would set aside as merged pull requests' local copies,
  through the planner Apply uses, and names the PRs it retires.
  ``local`` is the source tip the rest of status reports
  (``_update_source_tip``). Computing it adds no objects to the repository.
  None when there is no installed release to compare with.
  """
  local = local or _rev(repo, "HEAD")
  release = recorded_upstream_sha(repo)
  if not local or not release:
    return None
  key = (str(repo), local, release, target, _plan_evidence(repo))
  # Another status poll may clear the cache between a check and a read.
  cached = _overlay_summary_cache.get(key, _OVERLAY_SUMMARY_MISS)
  if cached is not _OVERLAY_SUMMARY_MISS:
    return cached
  try:
    summary = _compute_overlay_summary(repo, local, release, target)
  except Exception:
    log.warning("platform: could not summarize the local overlay", exc_info=True)
    summary = None
  _overlay_summary_cache.clear()
  _overlay_summary_cache[key] = summary
  return summary


def _compute_overlay_summary(
  repo: Path, local: str, release: str, target: str | None,
) -> dict:
  lines: dict[str, tuple[int, int]] = {}
  numstat = _git("diff", "--numstat", "-z", "--no-renames", release, local, repo=repo)
  for entry in numstat.stdout.split("\0"):
    added, _, rest = entry.strip("\n").partition("\t")
    removed, _, path = rest.partition("\t")
    if path:
      lines[path] = (
        int(added) if added.isdigit() else 0, int(removed) if removed.isdigit() else 0,
      )
  units = app_git.overlay_units(repo, local, release)
  sized = []
  for unit in units:
    files = [path for path in unit.paths if path in lines]
    if files:
      sized.append({
        "slug": unit.slug, "disposition": unit.disposition, "pr": unit.pr,
        "files": len(files),
        "added": sum(lines[path][0] for path in files),
        "removed": sum(lines[path][1] for path in files),
      })
  sized.sort(key=lambda item: item["added"] + item["removed"], reverse=True)
  set_aside: list[str] = []
  retired: tuple[app_git.RetiredPath, ...] = ()
  if target and _rev(repo, target) and not _is_ancestor(repo, target, local):
    # Exactly what Apply sets aside: superseded drafts and retired copies.
    # Status is a read, so the planner's commits go to a discarded store.
    with app_git.quarantined_objects(repo):
      tip, retired = app_git.set_aside_merged_work(repo, local, target)
      if tip != local:
        set_aside = sorted(app_git.endpoint_diff_paths(repo, local, tip) or ())
  added = sum(a for a, _r in lines.values())
  removed = sum(r for _a, r in lines.values())
  return {
    "release_sha": release,
    "files": len(lines), "added": added, "removed": removed,
    "unit_count": len(sized), "units": sized[:_OVERLAY_SUMMARY_UNITS],
    "retirable": {
      "files": len([path for path in set_aside if path]),
      "prs": sorted({item.pr for item in retired}),
    },
    "large": (
      len(lines) > _LARGE_OVERLAY_FILES or added + removed > _LARGE_OVERLAY_LINES
    ),
    "computed_for": [local, release],
  }


def platform_status(
  repo: Path = PLATFORM_REPO,
  *,
  target_sha: str | None = None,
) -> PlatformStatus:
  """Compute update availability on demand (no daemon, no polling, no fetch).

  Availability is an EXACT ancestry check against the selected release. Generic
  self-hosted callers use the release their channel follows
  (``_followed_release``; ``origin/main`` on Main); managed deployments pass the exact
  GHCR release SHA so Settings never advertises a Git commit that has no
  deployable image. Conflict and rolled-back states take precedence over a bare
  "available". Nothing here is remembered between reads except facts fixed by
  exact commit ids (``_is_ancestor``, ``_commit_timestamp``); refs, flags and
  the working tree are read afresh each time, so a restart or conflict is
  never hidden.
  """
  with _status_ref_reads():
    return _read_platform_status(repo, target_sha=target_sha)


def _release_can_install(repo: Path, followed: FollowedRelease, target: str | None) -> bool:
  """Whether the followed release can still install a rolled-back ``target``.

  A waiting channel offers nothing. An unrecorded target is judged by the
  channel alone; a recorded one must be carried by the followed release.
  """
  if followed.waiting or not followed.sha:
    return False
  if not target or not _rev(repo, target):
    return True
  return _is_ancestor(repo, target, followed.sha)


def _read_platform_status(
  repo: Path, *, target_sha: str | None,
) -> PlatformStatus:
  local = _update_source_tip(repo)
  recovery_refs = (
    _git("for-each-ref", "--format=%(refname)", _SET_ASIDE_PREFIX, repo=repo).stdout.splitlines()
    if (repo / ".git").exists() else []
  )
  image_sha = current_build_sha()
  served_sha = _served_platform_sha()
  upstream_sha = recorded_upstream_sha(repo)
  conflict = CONFLICT_FLAG.exists() or _reconcile_in_progress(repo)
  rolled_back = ROLLED_BACK_FLAG.exists()
  rollback = _read_rolled_back_flag() if rolled_back else None
  # A managed deployment names its exact release; no channel is consulted.
  followed = None if target_sha else _followed_release(repo)
  # A rollback flag is stale once its recorded target is already contained in
  # local main: the failed release (or an equivalent) has since landed, so there
  # is nothing left to repair. Mirror _reconcile_pass and stop projecting "needs
  # repair" — otherwise Settings shows a permanent ghost that no read/check path
  # clears. This projection is read-only; check_for_updates removes the file
  # under the reconcile lock.
  if rollback and rollback.get("target") and _is_ancestor(repo, rollback["target"], local):
    rolled_back = False
    rollback = None
  # Nor is a rollback repairable when the release this instance follows now
  # cannot install its target: after a switch to a channel with no finished
  # release, or whose release does not carry the failed one, "needs repair"
  # would offer what Review cannot deliver. The flag stays as history.
  if rollback and followed and not _release_can_install(repo, followed, rollback.get("target")):
    rolled_back = False
    rollback = None
  activation = _platform_activation_impact(repo, read_host=True)
  activation_state = _state_for_activation(activation)
  restart_needed = (
    activation["level"]
    == platform_activation.ActivationLevel.SERVER_RESTART.value
  )
  image_build_applied = serves_image_release(
    repo, served_sha, image_sha, activation=activation,
  )
  target = followed.sha if followed else _rev(repo, target_sha)
  if not target and not target_sha:
    raise PlatformUpdateError("platform_target_unavailable")
  channel = followed_channel()
  release_channel = ReleaseChannelStatus(
    channel=channel,
    version=(
      _stable_release_version(repo) if channel == platform_channel.STABLE else None
    ),
    waiting=followed.waiting if followed else None,
  )
  # Managed deployments may select a verified image release whose Git object
  # is not present in the persistent checkout yet. Preserve that exact selected
  # identity; self-hosted refs use the locally resolved commit.
  checked_target_sha = target_sha or target
  target_contained = bool(target) and _is_ancestor(repo, target, local)
  contained_upstream_sha = target if target_contained else (
    upstream_sha if upstream_sha and _is_ancestor(repo, upstream_sha, local) else None
  )
  contained_upstream_committed_at = _commit_timestamp(
    repo, contained_upstream_sha,
  )
  current_build_committed_at = _commit_timestamp(repo, image_sha)
  upstream_checked_at = _last_fetch_timestamp(repo)
  blocker = restart_blocker(repo)
  # Newer releases stacked up behind the update in flight wait until it
  # finishes or is cancelled; ``target`` is the last-fetched selected release.
  pending = unfinished_update(repo)
  if (pending is None and not activation["required_actions"]
      and read_prepared_update() is None and upstream_sha):
    _archive_observed_update_resolver(repo, upstream_sha)
  pinned = pending["target_sha"] if pending else None
  newer_available = bool(
    target and pinned and target != pinned
    and _is_ancestor(repo, pinned, target)
  )

  if conflict:
    flag = _read_conflict_flag() or {}
    paths = flag.get("paths") or _unmerged_paths(repo)
    restoring = (flag.get("overlay") or {}).get("restore")
    return PlatformStatus(
      state=PlatformUpdateState.CONFLICT.value, available=False,
      needs_restart=restart_needed, activation=activation,
      current_build_sha=image_sha,
      served_sha=served_sha,
      image_build_applied=image_build_applied,
      update_contains_image_release=False,
      checked_target_sha=checked_target_sha,
      installed_release_sha=upstream_sha,
      recorded_upstream_sha=upstream_sha,
      contained_upstream_sha=contained_upstream_sha,
      contained_upstream_committed_at=contained_upstream_committed_at,
      current_build_committed_at=current_build_committed_at,
      upstream_checked_at=upstream_checked_at,
      seed_required=False,
      conflict_paths=paths, conflict_chat_id=flag.get("chat_id"),
      # A restore installs no release, so none can be newer than it.
      newer_updates_available=newer_available and not restoring,
      rollback_target_sha=None, rollback_error=None,
      recovery_refs=recovery_refs,
      unfinished_update=pending,
      local_overlay=local_overlay_summary(repo, local=local, target=target),
      restart_blocker=blocker,
      release_channel=release_channel,
      restoring=restoring,
      )

  # A freshly published GHCR revision may not yet be in this clone's object
  # store. Its immutable SHA is still authoritative evidence that a different
  # release exists; the preview/check path fetches and proves the source object
  # before it creates an actionable plan.
  available = bool(target_sha or target) and not target_contained
  # Only an update that carries the image's own release brings them together.
  update_contains_image_release = bool(
    available and image_build_applied is False and target
    and _rev(repo, image_sha) and _is_ancestor(repo, image_sha, target)
  )

  if rolled_back:
    # A not-yet-landed target whose last apply failed (import probe or build).
    # Stale rollbacks whose target already landed were cleared above.
    state = PlatformUpdateState.ROLLED_BACK
    available = True
  elif activation_state is not PlatformUpdateState.UP_TO_DATE:
    state = activation_state
  elif available:
    state = PlatformUpdateState.AVAILABLE
  elif image_build_applied is False:
    state = PlatformUpdateState.SOURCE_UNCONFIRMED
  else:
    state = PlatformUpdateState.UP_TO_DATE

  return PlatformStatus(
    state=state.value, available=available, needs_restart=restart_needed,
    activation=activation,
    current_build_sha=image_sha,
    served_sha=served_sha,
    image_build_applied=image_build_applied,
    update_contains_image_release=update_contains_image_release,
    checked_target_sha=checked_target_sha,
    installed_release_sha=upstream_sha,
    recorded_upstream_sha=upstream_sha,
    contained_upstream_sha=contained_upstream_sha,
    contained_upstream_committed_at=contained_upstream_committed_at,
    current_build_committed_at=current_build_committed_at,
    upstream_checked_at=upstream_checked_at,
    seed_required=False, conflict_paths=[], conflict_chat_id=None,
    newer_updates_available=newer_available,
    rollback_target_sha=(rollback or {}).get("target"),
    rollback_error=(rollback or {}).get("error"),
    recovery_refs=recovery_refs,
    unfinished_update=pending,
    local_overlay=local_overlay_summary(repo, local=local, target=target),
    restart_blocker=blocker,
    release_channel=release_channel,
    restoring=None,
  )


def check_for_updates(
  repo: Path = PLATFORM_REPO,
  *,
  target_sha: str | None = None,
) -> PlatformStatus:
  """Owner-triggered "Check for updates": fetch origin, THEN report availability.

  :func:`platform_status` is deliberately fetch-free — it reads the refs the
  last explicit check/update left (``origin/main``, and on the Stable channel
  the newest finished release) — so this is the one on-demand path that
  refreshes them without waiting for a reboot.
  A missing clone/origin or failed fetch is an explicit error: returning status
  from a stale remote-tracking ref would tell the owner "No updates found" when
  the service never actually reached upstream. The fetch runs under
  :data:`RECONCILE_LOCK` so it can never fetch mid-reconcile. The working tree
  and ``main`` are untouched — a fetch only advances remote-tracking refs, so
  this is safe to run anytime and never mutates the served code.
  """
  if not (repo / ".git").exists():
    raise PlatformUpdateError("platform_repo_missing")
  if not _has_origin(repo):
    raise PlatformUpdateError("platform_origin_missing")
  with _reconcile_flock():
    stable = followed_channel() == platform_channel.STABLE
    # Asked before anything is fetched: a release that cannot be looked up
    # fails the check with every ref where it was.
    release = _newest_stable_release(repo) if stable else None
    # Do not rely on remote.origin.fetch: older single-branch checkouts may
    # have a configured refspec that cannot advance origin/main.
    refspecs = [OWNER_UPDATE_FETCH_REFSPEC]
    if release:
      refspecs += _stable_release_refspecs(release)
    if not _fetch(repo, *refspecs):
      raise PlatformUpdateError("platform_fetch_failed")
    if stable:
      _record_stable_release(repo, release)
    if target_sha and _rev(repo, target_sha) != target_sha:
      raise PlatformUpdateError("image_release_source_unavailable")
    followed = _followed_release(repo)
    local = _local_branch(repo)
    # A waiting channel names what is installed, not a release that was
    # reconciled: the marker stays where the last update left it.
    if followed.sha and not followed.waiting and _is_ancestor(repo, followed.sha, local):
      _set_upstream(repo, followed.sha)
    # Remove a stale rollback flag whose target already landed, so the owner's
    # explicit check clears the "needs repair" ghost for good (safe under the
    # reconcile lock; a live rollback is always for a not-yet-contained target).
    rollback = _read_rolled_back_flag()
    if rollback and rollback.get("target") and _is_ancestor(repo, rollback["target"], local):
      ROLLED_BACK_FLAG.unlink(missing_ok=True)
  return platform_status(repo, target_sha=target_sha)


def empty_platform_update_preview(
  *, current_sha: str | None = None, target_sha: str | None = None,
  image_digest: str | None = None,
) -> PlatformUpdatePreview:
  """A verified preview carrying no incoming changes or activation work."""
  incoming_activation = platform_activation.classify_activation([])
  return PlatformUpdatePreview(
    state=PlatformUpdateState.UP_TO_DATE.value, available=False,
    actionable=False, operation="none",
    current_sha=current_sha, target_sha=target_sha, plan_id=None,
    image_digest=image_digest,
    activation=incoming_activation,
    incoming_activation=incoming_activation,
    total_commits=0, commits_truncated=False,
    commits=[], files=[], diff=None, diff_truncated=False, conflict_paths=[],
    local_image_paths=[],
  )


def _with_prepared_image_requirement(
  activation: PlatformActivationImpact, record: Mapping,
) -> PlatformActivationImpact:
  """Add the prepared record's own image requirement to a diff-only impact.

  The boot gate swaps a ``requires_image`` release in only on its matching
  container image, while the diff classification judges paths alone — on a
  drifted instance it can report just a restart. A finish preview missing the
  image requirement sends the owner into a wasted restart, so the record's own
  flag is surfaced here.
  """
  image_level = platform_activation.ActivationLevel.IMAGE_REBUILD
  if (
    not record.get("requires_image")
    or image_level.value in activation["required_actions"]
  ):
    return activation
  digest = record.get("image_digest")
  return PlatformActivationImpact(
    level=image_level.value,
    required_actions=[*activation["required_actions"], image_level.value],
    deployment=activation["deployment"],
    reasons=[*activation["reasons"], platform_activation.ActivationReason(
      code="prepared_image_requirement",
      summary=(
        f"The prepared release swaps in only on its reviewed container image ({digest})."
        if digest
        else "The prepared release swaps in only on its reviewed container image, whose digest is not resolved yet."
      ),
      paths=[],
    )],
    guidance=[*activation["guidance"], platform_activation.guidance_for(
      image_level, activation["deployment"],
    )],
  )


def prepared_update_preview(
  repo: Path = PLATFORM_REPO,
) -> PlatformUpdatePreview | None:
  """Finish review for a prepared update: what its swap still needs."""
  record = read_prepared_update()
  if record is None or record["state"] != "prepared":
    return None
  # Finish leads to the swap: say what would stop it before the owner confirms.
  wait_for_swappable_source(repo)
  current = _update_source_tip(repo)
  activation = _with_prepared_image_requirement(
    _incoming_activation_impact(
      repo, record["snapshot"], record["prepared"], read_host=True,
    ),
    record,
  )
  preview = empty_platform_update_preview(
    current_sha=current, target_sha=record["target"],
    image_digest=record["image_digest"],
  )
  preview.update(
    state=PlatformUpdateState.ACTIVATION_NEEDED.value, actionable=True,
    operation="finish", activation=activation, incoming_activation=activation,
    plan_id=_update_plan_id(
      current, record["target"], record["image_digest"],
      evidence=_plan_evidence(repo),
    ),
  )
  local_report = record["local_tests"]
  if local_report is not None:
    preview["local_tests"] = local_report
  return preview


def _preview_commits(
  repo: Path, base: str, target: str,
) -> list[PlatformCommitSummary]:
  """The commits ``target`` adds beyond ``base`` (newest first), capped."""
  proc = _git(
    "log", f"--max-count={_PREVIEW_COMMIT_LIMIT}", "--format=%h%x1f%s",
    f"{base}..{target}", repo=repo, check=False,
  )
  if proc.returncode != 0:
    return []
  commits: list[PlatformCommitSummary] = []
  for line in proc.stdout.splitlines():
    if "\x1f" not in line:
      continue
    sha, subject = line.split("\x1f", 1)
    commits.append(PlatformCommitSummary(sha=sha.strip(), subject=subject.strip()))
  return commits


def _preview_commit_count(repo: Path, base: str, target: str) -> int:
  """Exact incoming commit count, independent of the rendered-list cap."""
  proc = _git(
    "rev-list", "--count", f"{base}..{target}", repo=repo, check=False,
  )
  if proc.returncode != 0:
    return 0
  try:
    return max(0, int(proc.stdout.strip()))
  except ValueError:
    return 0


def _preview_files(repo: Path, base: str, target: str) -> list[PlatformFileChange]:
  """Per-file change summary for ``base..target``.

  ``--name-status`` is authoritative for the path list + status letter (A/M/D/R);
  ``--numstat`` counts are merged in best-effort, keyed on the same path. A rename
  spells its numstat path differently, so its counts stay None — a display nicety,
  not load-bearing (the status letter still reads ``R``)."""
  by_path: dict[str, PlatformFileChange] = {}
  order: list[str] = []
  name_status = _git(
    "diff", "--name-status", f"{base}..{target}", repo=repo, check=False,
  )
  if name_status.returncode == 0:
    for line in name_status.stdout.splitlines():
      parts = line.split("\t")
      if len(parts) < 2:
        continue
      status = (parts[0].strip() or "M")[:1]
      path = parts[-1].strip()  # rename: last field is the new path
      if not path or path in by_path:
        continue
      by_path[path] = PlatformFileChange(
        path=path, status=status, insertions=None, deletions=None,
      )
      order.append(path)
  numstat = _git(
    "diff", "--numstat", f"{base}..{target}", repo=repo, check=False,
  )
  if numstat.returncode == 0:
    for line in numstat.stdout.splitlines():
      parts = line.split("\t")
      if len(parts) < 3:
        continue
      record = by_path.get(parts[-1].strip())
      if record is None:
        continue
      ins, dele = parts[0], parts[1]
      record["insertions"] = None if ins == "-" else (int(ins) if ins.isdigit() else None)
      record["deletions"] = None if dele == "-" else (int(dele) if dele.isdigit() else None)
  return [by_path[path] for path in order]


def _preview_diff(repo: Path, base: str, target: str) -> tuple[str | None, bool]:
  """The unified diff for ``base..target``, capped at :data:`MAX_PREVIEW_DIFF_CHARS`.
  Returns ``(diff, truncated)``; ``(None, False)`` when git could not produce it."""
  proc = _git(
    "diff", "--no-ext-diff", f"{base}..{target}", repo=repo, check=False,
  )
  if proc.returncode != 0:
    return None, False
  text = proc.stdout
  if len(text) > MAX_PREVIEW_DIFF_CHARS:
    return text[:MAX_PREVIEW_DIFF_CHARS], True
  return (text or None), False


class PlatformFileDiff(TypedDict):
  """Response shape for ``GET /api/platform/update-preview/file-diff``."""

  diff: str | None
  truncated: bool


def _renamed_from(repo: Path, base: str, target: str, path: str) -> str | None:
  """The old path when ``path`` arrives by a rename in ``base..target``.

  Limiting a diff to the new path alone hides the rename (it reads as a new
  file), so the caller adds the old path to its pathspec. Names only: the
  ``-z`` listing is bounded by the number of changed files, not their size.
  """
  listing = _git(
    "diff", "--no-ext-diff", "-M", "--name-status", "-z", f"{base}..{target}",
    repo=repo, check=False,
  )
  if listing.returncode != 0:
    return None
  fields = listing.stdout.split("\0")
  index = 0
  while index < len(fields) and fields[index]:
    status = fields[index]
    if status[:1] in ("R", "C"):
      old, new = fields[index + 1:index + 3]
      if status[:1] == "R" and new == path:
        return old
      index += 3
    else:
      index += 2
  return None


def preview_file_diff(
  repo: Path = PLATFORM_REPO, *, base: str, target: str, path: str,
) -> PlatformFileDiff:
  """One file's unified diff for a reviewed ``base..target``.

  The review's combined diff stops at :data:`MAX_PREVIEW_DIFF_CHARS`, so a large
  update loads each remaining file's diff when the owner opens it. Read-only;
  both revisions must already be commits in the clone (a preview made them so),
  and paths are matched literally. A renamed file shows as a rename. At most
  the same bound is read from Git, so one huge file never sits in memory whole.
  """
  for sha in (base, target):
    known = _git("cat-file", "-e", f"{sha}^{{commit}}", repo=repo, check=False)
    if known.returncode != 0:
      raise PlatformUpdateError("update_plan_stale")
  old_path = _renamed_from(repo, base, target, path)
  paths = [old_path, path] if old_path else [path]
  with subprocess.Popen(
    ["git", "-C", str(repo), "diff", "--no-ext-diff", "-M", f"{base}..{target}",
     "--", *(f":(literal){item}" for item in paths)],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace",
    env=_scrubbed_git_env(repo),
  ) as proc:
    # The read has no timeout of its own; a stuck Git ends it by being killed.
    watchdog = threading.Timer(_GIT_TIMEOUT, proc.kill)
    watchdog.start()
    try:
      text = proc.stdout.read(MAX_PREVIEW_DIFF_CHARS + 1)
      truncated = len(text) > MAX_PREVIEW_DIFF_CHARS
      if truncated:
        proc.kill()
      proc.stdout.close()
      returncode = proc.wait()
    finally:
      watchdog.cancel()
  if truncated:
    return PlatformFileDiff(diff=text[:MAX_PREVIEW_DIFF_CHARS], truncated=True)
  if returncode != 0:
    raise RuntimeError("git could not produce this file's diff")
  return PlatformFileDiff(diff=text or None, truncated=False)


def platform_update_preview(
  repo: Path = PLATFORM_REPO,
  *,
  target_sha: str | None = None,
  image_digest: str | None = None,
) -> PlatformUpdatePreview:
  """Read-only preview of the incoming platform update, for the Settings review
  step before Apply. Generic previews remain fetch-free, except that on the
  Stable channel a shallow clone is deepened first when Apply would deepen it
  (``_deepen_before_stable_review``). When a managed
  deployment supplies an exact GHCR target, this function may refresh the
  canonical remote ref solely to obtain and verify that immutable source tree;
  it never mutates the served branch or working tree.

  Shows the upstream-side changes the followed release brings since the shared
  merge base; local edits are excluded from the public diff. Conflicts are predicted
  with the same single final-tree merge Apply performs
  (:func:`_final_tree_merge`), so Review can hand a conflicting update straight
  to an agent instead of letting Apply discover it. Uncommitted edits are left
  out of the prediction: they keep changing until the update's snapshot.
  Availability is the same ancestry check :func:`platform_status` uses; an
  already-applied target can still have actionable activation work.
  Missing source or target provenance is an explicit error on both deployments;
  "unavailable" must never masquerade as "up to date."""
  # A missing clone has no snapshot to lock. Fail explicitly without requiring
  # a writable /data recovery surface; existing clones are checked under lock.
  if not (repo / ".git").exists():
    raise PlatformUpdateError("platform_repo_missing")
  with _reconcile_flock(blocking=False):
    preview = _platform_update_preview_unlocked(
      repo,
      target_sha=target_sha,
      image_digest=image_digest,
    )
    # Say so at review rather than letting Apply refuse a plan the owner
    # already approved. Nothing to do leaves a work branch alone.
    if preview["actionable"]:
      wait_for_swappable_source(repo)
    if "image_rebuild" in preview["activation"]["required_actions"]:
      current, target = preview["current_sha"], preview["target_sha"]
      base = _git(
        "merge-base", current, target, repo=repo, check=False,
      ).stdout.strip() or current
      preview["local_image_paths"] = local_image_changes(
        target, repo, local_change_base=base,
      )
    return preview


def _platform_update_preview_unlocked(
  repo: Path,
  *,
  target_sha: str | None = None,
  image_digest: str | None = None,
) -> PlatformUpdatePreview:
  """Build one preview while the reconcile lock holds its source snapshot."""
  local_sha = _update_source_tip(repo)
  if not target_sha:
    _deepen_before_stable_review(repo, local_sha)
  # Read before the merge is planned: evidence written meanwhile then leaves
  # this preview's id behind the plan it shows, which Apply refuses, instead
  # of approving a plan the owner never saw.
  evidence = _plan_evidence(repo)
  if target_sha:
    if not re.fullmatch(r"[0-9a-f]{40}", target_sha):
      raise PlatformUpdateError("image_release_invalid")
    if _rev(repo, target_sha) != target_sha:
      if not _fetch(repo, OWNER_UPDATE_FETCH_REFSPEC):
        raise PlatformUpdateError("image_release_source_unavailable")
    if _rev(repo, target_sha) != target_sha:
      raise PlatformUpdateError("image_release_source_unavailable")
  local = local_sha
  target = (
    _rev(repo, target_sha) if target_sha else _followed_release(repo).sha
  ) or None
  if not target:
    raise PlatformUpdateError("platform_target_unavailable")
  if image_digest is None:
    # A Stable release is reviewed, finished and retried as the image it
    # proved, whoever names the target (Review, Finish, the scheduled run).
    image_digest = release_image_digest(target, repo)
  available = not _is_ancestor(repo, target, local)
  if not available:
    preview = empty_platform_update_preview(
      current_sha=local_sha, target_sha=target,
      image_digest=image_digest,
    )
    activation = _platform_activation_impact(repo, release=target, read_host=True)
    if local_sha and target and activation["level"] != "live":
      preview.update(
        state=_state_for_activation(activation).value,
        actionable=True,
        operation="finish",
        plan_id=_update_plan_id(
          local_sha, target, image_digest, evidence=evidence,
        ),
        activation=activation,
      )
    return preview
  base = _git(
    "merge-base", local, target, repo=repo, check=False,
  ).stdout.strip() or local_sha
  if not base:
    # No shared base and no local tip to diff against — surface availability
    # without a diff rather than raising.
    incoming_activation = platform_activation.classify_activation(["backend/app"])
    return PlatformUpdatePreview(
      state=PlatformUpdateState.AVAILABLE.value, available=True,
      actionable=True, operation="update",
      current_sha=local_sha, target_sha=target,
      plan_id=(
        _update_plan_id(local_sha, target, image_digest, evidence=evidence)
        if local_sha else None
      ),
      image_digest=image_digest,
      activation=incoming_activation,
      incoming_activation=incoming_activation,
      total_commits=0, commits_truncated=False, commits=[], files=[],
      diff=None, diff_truncated=False, conflict_paths=[],
      local_image_paths=[],
    )
  # Apply's proven equivalence anchors can advance the shared tree beyond
  # Git's historical merge base. Do not show those already-incorporated paths
  # as new file changes; commit history and activation still use the real base.
  merged = _final_tree_merge(repo, local, target)
  change_base = merged.merge_base_oid or base
  diff, truncated = _preview_diff(repo, change_base, target)
  commits = _preview_commits(repo, base, target)
  total_commits = _preview_commit_count(repo, base, target)
  parked = _read_conflict_flag() or {}
  conflict_paths = parked.get("paths") or []
  retired: tuple[app_git.RetiredPath, ...] = ()
  if not conflict_paths:
    conflict_paths, retired = (
      merged.conflict_paths, merged.reconciliation.retired_paths,
    )
  # Review this incoming release on its own. Existing activation drift remains
  # visible in status after Apply, but must not turn an unrelated source update
  # into an image replacement or agent-only dead end.
  incoming_activation = _incoming_activation_impact(
    repo, base, target, read_host=True,
  )
  return PlatformUpdatePreview(
    state=PlatformUpdateState.AVAILABLE.value, available=True,
    actionable=True, operation="update",
    current_sha=local_sha, target_sha=target,
    plan_id=(
      _update_plan_id(local_sha, target, image_digest, evidence=evidence)
      if local_sha else None
    ),
    image_digest=image_digest,
    activation=incoming_activation,
    incoming_activation=incoming_activation,
    total_commits=total_commits,
    commits_truncated=total_commits > len(commits),
    commits=commits,
    files=_preview_files(repo, change_base, target),
    diff=diff, diff_truncated=truncated, diff_base=change_base,
    conflict_paths=sorted(set(conflict_paths)),
    retired_paths=[item.as_dict() for item in retired],
    local_image_paths=[],
  )


async def apply_platform_update(
  db: Session,
  *,
  plan_id: str,
  current_sha: str,
  target_sha: str,
  image_digest: str | None = None,
  repo: Path = PLATFORM_REPO,
  allow_image_activation: bool = False,
) -> PlatformApplyResult:
  """Complete an admitted Apply transaction even if its HTTP client leaves.

  Cancellation before this request acquires the update lock cancels it without
  mutation. Once admitted, the reconcile and its durable terminal status are
  one operation: a disconnected client may stop waiting, but cannot leave
  source published with progress still marked active.
  """
  started = asyncio.Event()
  task = asyncio.create_task(_apply_platform_update_guarded(
    db,
    plan_id=plan_id,
    current_sha=current_sha,
    target_sha=target_sha,
    image_digest=image_digest,
    repo=repo,
    allow_image_activation=allow_image_activation,
    started=started,
  ))
  try:
    return await asyncio.shield(task)
  except asyncio.CancelledError:
    if not started.is_set():
      task.cancel()
    else:
      log.warning(
        "platform Apply %s: client disconnected; the update continues and "
        "reports through update progress", plan_id[:12],
      )
    while not task.done():
      try:
        await asyncio.shield(task)
      except asyncio.CancelledError:
        continue
      except Exception:
        break
    if started.is_set():
      try:
        task.result()
      except Exception:
        log.exception("platform Apply failed after its client disconnected")
    raise


async def _apply_platform_update_guarded(
  db: Session,
  *,
  plan_id: str,
  current_sha: str,
  target_sha: str,
  image_digest: str | None = None,
  repo: Path = PLATFORM_REPO,
  allow_image_activation: bool = False,
  started: asyncio.Event,
) -> PlatformApplyResult:
  """Owner-triggered reconcile with an explicit activation remainder.

  Clean source can be live, restartable, or require an external deployment
  action.  Conflict/rollback leave the previous runtime and its remainder
  untouched.  The backend never invokes Docker, Caddy, or a provider control
  plane.
  """
  async with _APPLY_LOCK:
    started.set()
    return await asyncio.to_thread(
      _apply_platform_update_sync,
      plan_id=plan_id,
      current_sha=current_sha,
      target_sha=target_sha,
      image_digest=image_digest,
      repo=repo,
      allow_image_activation=allow_image_activation,
    )


def _apply_platform_update_sync(
  *,
  plan_id: str,
  current_sha: str,
  target_sha: str,
  image_digest: str | None,
  repo: Path,
  allow_image_activation: bool,
) -> PlatformApplyResult:
  """Own reconcile through terminal progress under one cross-process lock."""
  with _reconcile_flock():
    _set_update_progress(
      PlatformUpdatePhase.PREPARING,
      plan_id=plan_id,
      target_sha=target_sha,
      image_digest=image_digest,
      active=True,
    )

    def publish_progress(phase: PlatformUpdatePhase) -> None:
      _set_update_progress(
        phase,
        plan_id=plan_id,
        target_sha=target_sha,
        image_digest=image_digest,
        active=True,
      )

    try:
      existing_conflict = _read_conflict_flag() or {}
      res = _reconcile_under_lock(
        repo,
        target_ref=target_sha,
        plan_id=plan_id,
        current_sha=current_sha,
        image_digest=image_digest,
        allow_image_activation=allow_image_activation,
        progress=publish_progress,
        lock_already_held=True,
      )
      chat_id: str | None = None

      def record_current_activation(head: str | None) -> PlatformActivationImpact:
        return _record_update_activation(repo, head, res.target_sha, read_host=True)

      if res.status == "updated":
        publish_progress(PlatformUpdatePhase.FINALIZING)
        hook_refresh = _refresh_git_hooks(repo, res.hook_source_sha)
        if hook_refresh:
          log.warning("git hook refresh failed after platform update: %s", hook_refresh)
        # Compare what this process imported to the new head, not only the
        # incoming target: local commits made while uvicorn ran are part of the
        # same activation remainder.
        activation = record_current_activation(res.new_sha)
        state = _state_for_activation(activation)
      elif res.status == "conflict":
        # Keep the resolver gated behind the owner's next click. A conflict pass
        # rewrites the flag with target + paths, so preserve a previously opened
        # chat only when it belongs to this same target.
        target = res.target_sha or existing_conflict.get("upstream")
        existing_chat_id = (
          existing_conflict.get("chat_id")
          if target and existing_conflict.get("upstream") == target
          else None
        )
        chat_id = existing_chat_id
        _write_conflict_flag(
          target,
          res.conflict_paths or existing_conflict.get("paths") or [],
          existing_chat_id,
          overlay=res.overlay,
        )
        state = PlatformUpdateState.CONFLICT
      elif res.status == "rolled_back":
        state = PlatformUpdateState.ROLLED_BACK
      elif res.status == "up_to_date":
        head = _rev(repo, _local_branch(repo)) or res.pre_sha
        activation = record_current_activation(head)
        state = _state_for_activation(activation)
      else:  # offline / skipped — nothing changed; tell the UI plainly.
        raise PlatformUpdateError(res.error or res.status)

      if res.status in {"conflict", "rolled_back"}:
        activation = _platform_activation_impact(repo, read_host=True)

      final_phase = (
        PlatformUpdatePhase.BLOCKED
        if state in {PlatformUpdateState.CONFLICT, PlatformUpdateState.ROLLED_BACK}
        else PlatformUpdatePhase.COMPLETE
      )
      _set_update_progress(
        final_phase,
        plan_id=plan_id,
        target_sha=target_sha,
        image_digest=image_digest,
        active=False,
        error=res.error if state is PlatformUpdateState.ROLLED_BACK else None,
      )
      return PlatformApplyResult(
        state=state.value,
        needs_restart=(
          _state_for_activation(activation) is PlatformUpdateState.RESTART_NEEDED
        ),
        activation=activation,
        upstream_commit=res.target_sha,
        merge_commit=res.new_sha if res.status == "updated" else None,
        conflict_paths=res.conflict_paths,
        chat_id=chat_id,
        phase=final_phase.value,
        reconciliation=res.reconciliation.as_dict(),
        error=res.error if state is PlatformUpdateState.ROLLED_BACK else None,
      )
    except Exception as exc:
      phase = PlatformUpdatePhase.FAILED
      _set_update_progress(
        phase,
        plan_id=plan_id,
        target_sha=target_sha,
        image_digest=image_digest,
        active=False,
        error=str(exc)[:_ERROR_EXCERPT_CHARS] or exc.__class__.__name__,
      )
      raise


@dataclass
class _OverlayFinishTask:
  """The one overlay finish this process owns: its release and admission."""

  target_sha: str
  admitted: asyncio.Future
  task: asyncio.Task


_overlay_finish_task: _OverlayFinishTask | None = None


def _overlay_finish_id(flag: dict, parked: dict, answer: str) -> str:
  """Identity of one finish: the frozen parked merge plus the exact answer.

  A re-parked merge (fresh markers, a newer live side) or a re-staged answer
  is a different operation; repeating the same request is the same one.
  """
  material = "\0".join([
    "mobius-overlay-finish-v1", str(flag.get("upstream") or ""),
    *(str(parked.get(key) or "") for key in (
      "mode", "stage", "target", "served", "pre", "left", "right", "base",
      "live", "worktree", "image_digest",
    )),
    "replay" if parked.get("replay") else "", answer,
    # Only a restore adds its saved commit, so an update's id stays as it was.
    *([str(parked.get("saved") or "")] if parked.get("restore") else []),
  ])
  return hashlib.sha256(material.encode()).hexdigest()


def _finish_overlay_operation_sync(
  *,
  target_sha: str,
  retry_operation_id: str | None,
  repo: Path,
  admitted: Callable[[PlatformUpdateProgress], None],
) -> PlatformUpdateProgress:
  """Admit, then own one overlay finish under the cross-process lock.

  Admission reads the parked merge and the staged answer once; a refusal
  changes nothing and writes no progress. The admitted operation publishes
  its phases and exactly one terminal record. A repeated request returns
  the recorded operation rather than running it again. A failed one runs
  again only when ``retry_operation_id`` names it; a retry id that names
  another operation, or one with no recorded outcome, is refused.
  """
  with contextlib.ExitStack() as held:
    _enter_reconcile_flock_briefly(held)
    # This process holds the Apply lock, so taking the reconcile lock did not
    # retire a record a dead process left active. Nothing else owns it now;
    # retire it so a crashed finish is never silently run again.
    retired = _retire_dead_progress()
    latest = platform_update_progress()
    # Whatever finish the record names is proven gone (this process owns the
    # only finish, and holds both locks): end test runners it left behind,
    # even when an older updater's retirement dropped its ``operation``.
    # Retiring it just ended them; nothing could start more since.
    if latest["plan_id"] != retired:
      _end_finish_test_processes(latest["plan_id"])
    flag = _read_conflict_flag() or {}
    parked = flag.get("overlay") or {}
    if parked.get("mode") != "net":
      if (
        retry_operation_id is None
        and latest.get("operation") == _OVERLAY_FINISH
        and latest["target_sha"] == target_sha and not latest["active"]
      ):
        # It already ended and cleared its park (a lost reply): report it.
        return latest
      raise PlatformUpdateError("No parked net-tree platform resolution.")
    _refuse_checkout_in_resolver_copy(_parked_worktree(repo, parked))
    candidate = _candidate_state(_parked_worktree(repo, parked))
    flag, parked, answer = _parked_answer(repo)
    if parked.get("target") != target_sha:
      raise PlatformUpdateError(
        "The parked resolution belongs to another release. Read "
        "/api/platform/status and finish the release it names."
      )
    operation_id = _overlay_finish_id(flag, parked, answer)
    # The id alone identifies the record: an older image's boot retires it
    # without ``operation``, and a sha256 over this namespace never equals an
    # Apply plan id.
    recorded = latest["plan_id"] == operation_id
    if retry_operation_id is not None:
      if retry_operation_id != operation_id:
        raise PlatformUpdateError(
          "retry_operation_id names another finish: the parked merge or the "
          "staged answer changed since. Repeat the request without it."
        )
      if not recorded:
        raise PlatformUpdateError(
          "No recorded finish matches retry_operation_id. Read "
          "/api/platform/update-progress; repeat without it only to start "
          "this finish."
        )
      if latest["phase"] != PlatformUpdatePhase.FAILED.value:
        return latest  # It did not fail; there is nothing to run again.
    elif recorded:
      return latest
    if operation_id != latest["plan_id"]:  # Its runners were ended above.
      _end_finish_test_processes(operation_id)
    # A re-parked late-edit flag can lack the digest its Apply recorded; keep
    # that reviewed image for the same release (applied_release_digest).
    image_digest = parked.get("image_digest") or (
      latest["image_digest"] if latest["target_sha"] == target_sha else None
    )

    def publish(phase: PlatformUpdatePhase) -> None:
      _set_update_progress(
        phase, plan_id=operation_id, target_sha=target_sha,
        image_digest=image_digest, active=True, operation=_OVERLAY_FINISH,
      )

    publish(PlatformUpdatePhase.PREPARING)
    try:
      admitted(platform_update_progress())
      with local_change_tests.process_marker(_finish_test_marker(operation_id)):
        result, cause = _continue_parked_resolution(
          repo, flag, parked, answer, candidate, progress=publish,
        )
    except Exception as exc:
      _set_update_progress(
        PlatformUpdatePhase.FAILED, plan_id=operation_id, target_sha=target_sha,
        image_digest=image_digest, active=False, operation=_OVERLAY_FINISH,
        error=str(exc)[-_ERROR_EXCERPT_CHARS:] or exc.__class__.__name__,
      )
      raise
    known = result in _OVERLAY_FINISH_RESULTS
    _set_update_progress(
      PlatformUpdatePhase.COMPLETE if result in {"prepared", "updated"}
      else PlatformUpdatePhase.BLOCKED if known else PlatformUpdatePhase.FAILED,
      plan_id=operation_id, target_sha=target_sha, image_digest=image_digest,
      active=False, operation=_OVERLAY_FINISH,
      result=result if known else None,
      # A rollback keeps its cause, as Apply records it; an ``error`` outcome
      # (an incomplete transition boot recovery owns) keeps its own.
      error=cause[-_ERROR_EXCERPT_CHARS:] if cause else (
        None if known else f"The finish ended with status {result}."
      ),
    )
    return platform_update_progress()


# Brief holders of the reconcile lock (a progress read, a Wait's probe, a
# status supervisor) must not turn a finish request into a refusal.
_FINISH_LOCK_WAIT_SECONDS = 5.0


def _enter_reconcile_flock_briefly(stack: contextlib.ExitStack) -> None:
  deadline = time.monotonic() + _FINISH_LOCK_WAIT_SECONDS
  while True:
    try:
      stack.enter_context(_reconcile_flock(blocking=False))
      return
    except PlatformUpdateError as exc:
      if str(exc) != "platform_update_in_progress" or time.monotonic() >= deadline:
        raise
    time.sleep(0.1)


async def finish_platform_overlay_update(
  *,
  target_sha: str,
  retry_operation_id: str | None = None,
  repo: Path = PLATFORM_REPO,
) -> PlatformUpdateProgress:
  """Start or join the backend-owned finish of the parked resolution.

  Returns once the operation is admitted (or refused), not when it ends: the
  commit, startup check and local-change tests can outlast any agent turn.
  The admitted operation is owned here like an admitted Apply: it holds the
  Apply and reconcile locks, ignores its caller leaving, and reports through
  ``/api/platform/update-progress``. A request while it runs for the same
  release joins it. If the process dies, the next lock holder or progress
  read retires the record as failed; nothing replays it.
  """
  global _overlay_finish_task
  running = _overlay_finish_task
  if running is not None and not running.task.done():
    if running.target_sha != target_sha:
      raise PlatformUpdateError("platform_update_in_progress")
    await asyncio.shield(running.admitted)
    return platform_update_progress()
  if _APPLY_LOCK.locked():
    raise PlatformUpdateError("platform_update_in_progress")
  loop = asyncio.get_running_loop()
  admitted: asyncio.Future = loop.create_future()
  operation_started = False

  def settle_admission(outcome) -> None:
    if admitted.done():
      return
    if isinstance(outcome, BaseException):
      admitted.set_exception(outcome)
    else:
      admitted.set_result(outcome)

  def admit_from_worker(progress: PlatformUpdateProgress) -> None:
    nonlocal operation_started
    operation_started = True
    loop.call_soon_threadsafe(settle_admission, progress)

  async def own() -> PlatformUpdateProgress:
    from app.settled import run_settled

    try:
      # Refuse rather than queue behind an Apply that won the lock first:
      # admission must answer promptly.
      if _APPLY_LOCK.locked():
        raise PlatformUpdateError("platform_update_in_progress")
      async with _APPLY_LOCK:
        progress = await run_settled(
          _finish_overlay_operation_sync, target_sha=target_sha,
          retry_operation_id=retry_operation_id, repo=repo,
          admitted=admit_from_worker,
        )
    except BaseException as exc:
      # Only shutdown cancels this task; before admission nothing changed.
      settle_admission(
        exc if isinstance(exc, Exception)
        else PlatformUpdateError("Möbius is stopping; nothing was finished."),
      )
      raise
    settle_admission(progress)
    if operation_started and progress["result"] == "conflict":
      try:
        await _notify_reconflicted_resolver(progress["plan_id"])
      except Exception:
        log.exception(
          "could not notify platform resolver of new conflict %s",
          progress["plan_id"],
        )
    return progress

  def report(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
      log.warning(
        "platform overlay finish for %s ended: %s",
        target_sha[:12], task.exception(),
      )
    # Every admission outcome has been seen; a caller that left never reads it.
    if admitted.done() and not admitted.cancelled():
      admitted.exception()

  task = asyncio.create_task(own())
  task.add_done_callback(report)
  _overlay_finish_task = _OverlayFinishTask(target_sha, admitted, task)
  return await asyncio.shield(admitted)


_RECONFLICT_NOTICE_PATHS = 40
_RECONFLICT_NOTICE_FIELD_CHARS = 300


def _reconflict_notice_owed(progress: PlatformUpdateProgress) -> bool:
  """Whether this progress record is an ended overlay finish that re-conflicted."""
  return (
    progress.get("operation") == _OVERLAY_FINISH and not progress["active"]
    and progress.get("result") == "conflict" and bool(progress["plan_id"])
  )


async def notify_owed_reconflict() -> bool:
  """Deliver the re-conflict notice the latest finish still owes, if any.

  The finish records its ``conflict`` before it notifies, so a process exit
  or failure in between would lose the notice. The platform update watch
  calls this each pass; the notice's stable id makes a repeat a no-op.
  """
  progress = platform_update_progress()
  if not _reconflict_notice_owed(progress):
    return False
  return await _notify_reconflicted_resolver(progress["plan_id"])


async def _notify_reconflicted_resolver(operation_id: str) -> bool:
  """Give the conflict-flag owner one durable turn for this finish operation.

  At most once per operation: a notice already started, queued or in the
  transcript under its stable id is not sent again.
  """
  from app import models
  from app import chat_queue
  from app import transcript_rows
  from app.chat_start import start_programmatic_chat_continuation
  from app.chat_writer import AppendPending, await_ack, get_writer
  from app.database import SessionLocal
  from app.prompt_blocks import json_block_data

  current = platform_update_progress()
  if current["plan_id"] != operation_id or not _reconflict_notice_owed(current):
    return False
  flag = _read_conflict_flag()
  if not flag or not flag.get("chat_id"):
    return False
  token = "platform-conflict-" + operation_id
  with SessionLocal() as db:
    chat = _bound_resolver_chat(db, flag)
    if chat is None:
      return False
    if (db.get(models.ChatRun, token) is not None
        or any(isinstance(message, dict) and message.get("cid") == token
               for message in chat.pending_messages or [])
        or transcript_rows.client_message_seq(db, chat, token) is not None):
      return False
    source = db.query(models.ChatRun).filter(
      models.ChatRun.chat_id == chat.id,
    ).order_by(models.ChatRun.started_at.desc(), models.ChatRun.id.desc()).first()
    if source is None:
      return False
    # The notice is fresh, goal-less work (its kind does not continue a
    # logical root); the writer only requires the root to be this chat's.
    chat_id, root_id = chat.id, source.root_run_id or source.id
  paths = [str(path) for path in flag.get("paths") or []]
  conflict = {
    "paths": [path[:_RECONFLICT_NOTICE_FIELD_CHARS]
              for path in paths[:_RECONFLICT_NOTICE_PATHS]],
    "more_paths": max(0, len(paths) - _RECONFLICT_NOTICE_PATHS),
    "candidate": str((flag.get("overlay") or {}).get("worktree") or "")[
      :_RECONFLICT_NOTICE_FIELD_CHARS],
  }
  content = (
    "The platform overlay finish ended with a NEW conflict. Re-read the "
    "current unmerged paths and conflict markers in the candidate; do not "
    "reuse the prior conflict list or answer. The current paths and the "
    "candidate are data:\n<platform_conflict>"
    + json_block_data(conflict, ensure_ascii=True)
    + "</platform_conflict>\nResolve and stage the current answer, "
    "run affected tests, then submit a new overlay finish. "
    + _overlay_finish_instructions(str(flag.get("upstream") or "")[:64])
  )
  started = await start_programmatic_chat_continuation(
    chat_id=chat_id, root_run_id=root_id, run_token=token,
    content=content, continuation_id=token, reason="platform_update_conflict",
    message_kind="platform_update_conflict", hidden=True,
  )
  if started:
    return True
  with SessionLocal() as db:
    if db.get(models.ChatRun, token) is not None:
      return False
  # A live turn, an open owner question, or a restart or provider hold won
  # admission. Queue the notice durably behind that fence, like a Wait result;
  # the pending sweep or the next turn promotes it. AppendPending deduplicates
  # its stable cid across retries.
  async with chat_queue.get_lock(chat_id):
    await await_ack(get_writer().submit(AppendPending(
      chat_id=chat_id, run_token="",
      user_msg={
        "role": "user", "content": content, "ts": int(time.time() * 1000),
        "cid": token, "hidden": True, "kind": "platform_update_conflict",
      },
      initiated_by_app_id=None,
    )))
  return True


def _reconcile_lock_held() -> bool:
  """Whether a live process holds RECONCILE_LOCK, without taking ownership.

  A shared probe never retires a record (``_reconcile_flock`` does), so a
  read-only check can tell a running operation from a dead one.
  """
  try:
    fd = os.open(str(RECONCILE_LOCK), os.O_RDONLY)
  except FileNotFoundError:
    return False
  try:
    try:
      fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
      return True
    fcntl.flock(fd, fcntl.LOCK_UN)
    return False
  finally:
    os.close(fd)


def overlay_finish_check(operation_id: str) -> int:
  """Read-only ``declare_wait`` check for one overlay finish operation.

  Exit 1 silently while it runs; 0 with its record once it ended or its
  process died (the woken agent reads ``/api/platform/update-progress``,
  which retires a dead record); 2 when the record no longer names it.
  """
  progress = platform_update_progress()

  def running() -> bool:
    return (
      progress["active"] and progress["plan_id"] == operation_id
      and _reconcile_lock_held()
    )

  if running():
    return 1
  if progress["active"]:
    # It may have ended between the read and the probe: a finish writes its
    # terminal record before it releases the lock, so read it again.
    progress = platform_update_progress()
    if running():
      return 1  # A retry of it started meanwhile.
  # The id alone: an older image's boot retires the record without its
  # ``operation`` field.
  if progress["plan_id"] != operation_id:
    print(
      "The platform update record no longer names this finish operation; "
      "read /api/platform/update-progress and /api/platform/status."
    )
    return 2
  if progress["active"]:
    print("Möbius stopped before this finish operation ended.")
  print(json.dumps(progress, sort_keys=True))
  return 0


# A second click (or startup) waits for the first, then finds the chat it bound.
_resolver_creation_lock = asyncio.Lock()


async def create_platform_conflict_resolver_chat(
  db: Session, repo: Path = PLATFORM_REPO, *, replace_chat_id: str | None = None,
  agent=None, automatic: bool | None = None,
) -> PlatformConflictResolverChatOut:
  """Create or return the owner-clicked resolver chat for a platform conflict.

  The conflict flag's ``chat_id`` is the resolver's identity.
  ``replace_chat_id`` names a bound chat the caller found unusable (it cannot
  take a system turn): a new resolver replaces it and is bound to the update,
  unless a concurrent caller already replaced it, whose chat is returned.
  """
  async with _resolver_creation_lock:
    flag = _read_conflict_flag() or {}
    if not (CONFLICT_FLAG.exists() or _reconcile_in_progress(repo)):
      raise PlatformUpdateError("No unresolved platform update conflict.")

    existing = _bound_resolver_chat(db, flag)
    if existing is not None and existing.id != replace_chat_id:
      return PlatformConflictResolverChatOut(
        chat_id=existing.id, created=False, started=False,
      )

    conflict_paths = flag.get("paths") or _unmerged_paths(repo)
    target_sha = flag.get("upstream") or _followed_release(repo).sha
    parked = flag.get("overlay")
    if not target_sha:
      raise PlatformUpdateError("Platform conflict target is unavailable.")
    # The scheduled run passes True before it records its wait; every other
    # caller (Settings, boot recovery) reads whether a run waits on this release.
    if automatic is None:
      automatic = _automatic_run_awaits_agent(target_sha)
    # Only set choices are passed, so the manual path calls exactly as before.
    choices: dict = {"agent": agent} if agent is not None else {}
    if automatic:
      choices["automatic"] = True
    result = await spawn_platform_conflict_chat(
      db, conflict_paths, target_sha, parked, **choices,
    )
    if result is None:
      raise PlatformUpdateError("Could not open resolver chat.")

    _write_conflict_flag(
      target_sha,
      conflict_paths,
      result["chat_id"],
      overlay=parked,
    )
    return result


async def resume_platform_conflict_resolver(
  db: Session, repo: Path = PLATFORM_REPO, *, agent=None,
) -> PlatformConflictResolverChatOut:
  """Start the stalled resolver again: a new turn in its bound chat when it
  exists and is idle, otherwise a new resolver chat bound to the update.

  A bound chat with no explicitly selected model cannot take a system turn
  (``require_programmatic_chat_model``), so it is replaced the same way.
  """
  from app.chat_start import ProgrammaticChatModelRequired, start_programmatic_chat_turn

  flag = _read_conflict_flag() or {}
  if not flag.get("upstream"):
    raise PlatformUpdateError("No unresolved platform update conflict.")
  chat = _bound_resolver_chat(db, flag)
  if chat is None:
    return await create_platform_conflict_resolver_chat(db, repo, agent=agent)
  if _resolver_is_busy(db, chat):
    return PlatformConflictResolverChatOut(chat_id=chat.id, created=False, started=False)
  try:
    started = await start_programmatic_chat_turn(
      chat_id=chat.id, title=chat.title, provider=chat.provider,
      content=_platform_conflict_resolver_resume_message(flag),
    )
  except ProgrammaticChatModelRequired:
    return await create_platform_conflict_resolver_chat(db, repo, replace_chat_id=chat.id, agent=agent)
  return PlatformConflictResolverChatOut(chat_id=chat.id, created=False, started=started)


def _automatic_run_awaits_agent(target_sha) -> bool:
  # Imported here: the automatic update modules import this one.
  from app.platform_auto_update import automatic_run_awaits_agent

  try:
    return automatic_run_awaits_agent(target_sha)
  except Exception:
    # An unreadable schedule record never blocks the owner's own resolver.
    log.warning("could not read the automatic update record", exc_info=True)
    return False


def _platform_conflict_resolver_resume_message(flag: dict) -> str:
  """Where the stopped resolution stands, then the same instructions this
  kind of conflict was opened with (``_platform_conflict_resolver_message``):
  an older updater's conflict is abandoned, not continued."""
  overlay = flag.get("overlay") or None
  state = ""
  if overlay and (overlay.get("replay") or overlay.get("mode") == "net"):
    remaining = _remaining_conflict_paths(flag)
    state = (
      " These files still have conflict markers: " + ", ".join(remaining) + "."
      if remaining else
      " Every file is resolved and staged, so an answer is waiting to be continued."
    )
  return (
    "The owner asked you to resume this platform update; it stopped before "
    f"finishing.{state} If you cannot finish, say exactly why, so the owner "
    "can retry or cancel the update in Settings.\n\n"
    + _platform_conflict_resolver_message(
      str(flag.get("upstream") or ""), list(flag.get("paths") or []), overlay,
      automatic=_automatic_run_awaits_agent(flag.get("upstream")),
    )
  )


# Shared by every agent the owner asks to unblock an update: the owner's request
# covers finishing that exact update, through the same controls Settings uses.
FINISH_UPDATE_INSTRUCTIONS = (
  "finish this same update yourself; the owner's request to resolve it "
  "covers that. Read `mapi '/api/platform/update-preview?intent=finish'`: it "
  "names the prepared release and never offers a newer one. If "
  "`activation.required_actions` includes `image_rebuild`, POST its "
  "`plan_id`, `current_sha`, `target_sha` and `image_digest` to "
  "`/api/platform/rebuild`: the prepared update is swapped in at that "
  "container cutover and Möbius restarts once. Otherwise request a restart "
  "with the restart card; the prepared update is swapped in at that restart. "
  "Either way this chat resumes after boot: confirm the release is running. "
  "A plain restart never swaps in an update that needs a new image. If it "
  "cannot finish, say exactly why: Settings keeps offering Finish update for "
  "this release until it does, and Cancel update until it is swapped in."
)

# For an agent a scheduled automatic update is waiting on: that run finishes
# the update by the owner's Settings choices, so the agent must not.
AUTOMATIC_UPDATE_STOP_INSTRUCTIONS = (
  "stop there. A scheduled automatic update started this merge and finishes "
  "it by the owner's choices in Settings: a restart when no chat is working, "
  "the container replacement, or Finish update for the owner. Do not request "
  "a restart and do not POST to `/api/platform/rebuild`. Tell the owner the "
  "merge is ready and that Settings shows how it finishes: the scheduled "
  "update, or Restart / Finish update there if automatic updates were "
  "turned off meanwhile."
)


def _overlay_finish_instructions(target_sha: str) -> str:
  """How a resolver hands its staged answer to the backend-owned finish.

  The checks can outlast a turn's foreground command, so the backend owns
  them; the chat follows the exact operation through an ordinary Wait.
  """
  return (
    "finish it through the update owner: `mapi -X POST "
    "/api/platform/overlay-finish -d '{\"target_sha\":\"" + target_sha
    + "\"}'`. It answers at once while Möbius commits exactly the staged "
    "answer and runs the checks; `plan_id` names this finish operation, and "
    "it continues if this turn ends. Never run it from a shell instead. Do "
    "not edit the candidate or `/data/platform` until it ends: candidate "
    "edits are not part of it (any are set aside under `recovery_refs` in "
    "`/api/platform/status`). A refusal (409) changed nothing; fix what it "
    "names, or, when another update task holds it, repeat the same request "
    "shortly. Repeating the request joins a running finish or returns the "
    "recorded outcome; it never runs one twice. If the reply is still "
    "`active`, declare a wait with condition owner `Möbius platform "
    "update`, command `cd /data/platform/backend && python3 -c \"from "
    "app.platform_update import overlay_finish_check as c; raise "
    "SystemExit(c('PLAN_ID'))\"` with that `plan_id`, interval 60 and "
    "deadline 3600 seconds, then end the turn: it resumes here when the "
    "operation ends. If the deadline passes while it is still `active`, "
    "repeat the request (it joins) and declare the wait again. Then read "
    "`mapi /api/platform/update-progress` and match its `plan_id` to the "
    "latest finish operation you submitted; an older plan's terminal "
    "`result` does not describe your latest finish. Read "
    "`mapi /api/platform/status` too: its `unfinished_update`, "
    "`conflict_paths`, and `needs_restart` are authoritative for what "
    "remains now. Do not request a restart because an old plan says "
    "`conflict` when current status shows the update is finished. For the "
    "matching plan, `result` is its outcome. "
    "`phase: failed` carries the `error`, and nothing was retried. With a "
    "changed staged answer, just finish again. To run the same answer "
    "again, because Möbius stopped or restarted, or because you fixed a "
    "cause outside the staged answer, repeat the request with "
    "`\"retry_operation_id\"` set to that `plan_id`; without it, repeating "
    "returns the recorded failure. "
  )


def _platform_conflict_resolver_message(
  target_sha: str,
  conflict_paths: list[str],
  overlay: dict | None = None,
  *, automatic: bool = False,
) -> str:
  """Instructions bound to the exact release the owner reviewed and applied.
  ``automatic``: a scheduled run waits on this agent and finishes the update
  itself, so the agent prepares it and stops."""
  files = ", ".join(conflict_paths) if conflict_paths else "some files"
  review = ""
  # Working-edit conflicts include the saved uncommitted snapshot; the
  # incoming side may already contain the resolved committed changes. A flag
  # written without the fixed snapshots (an older updater) gets no
  # two-sided review text rather than an error.
  source = right = base = merged = None
  unmarked: list[str] = []
  if overlay and overlay.get("mode") == "net":
    source = _parked_left(overlay)
    right, base = overlay.get("right"), overlay.get("base")
    merged = overlay.get("merged")
    marked = set(overlay.get("paths") or conflict_paths)
    unmarked = [
      path for path in overlay.get("merged_conflicts") or [] if path not in marked
    ]
  if source and right and base:
    review = (
      "Integrate the intended changes from both fixed snapshots, not a winning "
      "side's files. Preserve local behavior and incoming protections in one "
      "coherent implementation; ask the owner about genuinely incompatible "
      "behavior, not ordinary code conflicts. PR status is not evidence that "
      "this incoming snapshot contains a replacement.\n\n"
      "Git has already merged every other change, so do not read either "
      "side's whole diff. For each marked file, read what each side changed "
      f"from their common base: `git diff {base} {source} -- <file>` (local) "
      f"and `git diff {base} {right} -- <file>` (incoming). When a side's "
      "change there depends on other files (a renamed function, a new field, "
      "a migration), find them with `git grep` in the candidate and read "
      "their side diffs the same way. After resolving and staging, "
      "check each marked file against both inputs, so neither side's intended "
      f"change is undone: `git diff --cached {source} -- <file>` (what changes "
      f"for local) and `git diff --cached {right} -- <file>` (what changes "
      "for incoming). " + _beyond_git_merge_check(merged, unmarked) + "Use tests from both input "
      "snapshots as evidence of intended behavior; adapt tests when needed "
      "without dropping their protections. Verify the affected contracts from "
      "both sides in the candidate (`scripts/wt-pytest.sh <tests>` for Python; "
      "`scripts/wt-npm.sh run -s <test-script>` for frontend). These "
      "worktree runners share the main checkout's installed dependencies, "
      "including `node_modules`; do not run bare npm in the candidate. Passing "
      "only the tests left after resolution does not prove preservation.\n\n"
    )
  if overlay and overlay.get("replay"):
    return (
      "Möbius just finished a platform update. Edits made on the previous "
      "version while it was being finished overlap it in: " + files + ". "
      "Other chats may continue while these edits are merged back; each must "
      "verify its own files before relying on them.\n\n"
      f"Resolve the marked files in `{overlay.get('worktree')}`, keeping "
      "both the update and the intent of those edits.\n\n"
      + review + "Stage the resolved files, then "
      + _overlay_finish_instructions(str(overlay.get("target") or target_sha))
      + "It merges your answer into the live checkout with the normal build "
      "and import checks. If `result` is `conflict`, newer live edits "
      "overlap your answer; re-read the CURRENT unmerged paths and fresh "
      "markers in the candidate, then resolve and finish again. When "
      "it is `updated`, " + (
        AUTOMATIC_UPDATE_STOP_INSTRUCTIONS if automatic else
        "request a restart so the server loads the merged edits."
      )
    )
  if overlay and overlay.get("restore"):
    return (
      "The owner is restoring saved changes onto the Möbius it runs now, and "
      "both changed these paths: " + files + ". The running platform is "
      "untouched, and the saved changes stay saved whatever happens here. In "
      "the commands below, local is the saved changes and incoming is the "
      "running code.\n\n"
      f"Resolve the marked files in `{overlay.get('worktree')}`, keeping both "
      "the running code and the intent of the saved changes.\n\n"
      + review + "Stage the resolved files, then "
      + _overlay_finish_instructions(str(overlay.get("target") or target_sha))
      + "It puts your answer on the live checkout with the normal build and "
      "import checks; no update is installed. If `result` is `conflict`, "
      "newer live edits overlap your answer; re-read the CURRENT unmerged "
      "paths and fresh markers in the candidate, then resolve and finish "
      "again. When it is `updated`, request a restart so the server loads the "
      "restored changes."
    )
  if overlay and overlay.get("mode") == "net":
    opening = (
      "The platform update compared the final local source with the reviewed "
      "upstream source once. Both changed these paths: " + files + ".\n\n"
      if conflict_paths else
      "The owner asked you to finish a platform update that was predicted to "
      "overlap local changes.\n\n"
    )
    return opening + _conflict_units_guidance(overlay) + (
      "The running platform is untouched. Resolve all marked files together "
      f"in the isolated candidate at `{overlay.get('worktree')}`.\n\n"
      + (review + "Then " if review else (
        "Preserve the intended local behavior and the incoming upstream "
        "behavior, including both sides' tests. "
        "Stage the resolved files, run the tests covering them from the "
        "candidate (`scripts/wt-pytest.sh <tests>` for Python or "
        "`scripts/wt-npm.sh run -s <test-script>` for frontend; both share "
        "the main checkout's installed dependencies), then "
      )) + _overlay_finish_instructions(
        str(overlay.get("target") or target_sha),
      ) + "It commits "
      "your answer on the reviewed release and runs the same startup check "
      "the next boot will, without touching the live checkout. Edits other "
      "chats make meanwhile are not part of this update; they are merged "
      "back after it boots. When `result` is `prepared`, "
      + (AUTOMATIC_UPDATE_STOP_INSTRUCTIONS if automatic else FINISH_UPDATE_INSTRUCTIONS)
    )
  return (
    "This platform update conflict was recorded by an older updater "
    f"(reviewed target `{target_sha}`; files: {files}). The running "
    "platform is untouched. Preserve any resolution you still need, then "
    "abandon it with `cd /data/platform/backend && python3 -c \"from "
    "app.platform_update import abandon_platform_overlay_update as a; "
    "print(a())\"` and ask the owner to review the update again, which "
    "compares the final local and upstream trees once."
  )


def _beyond_git_merge_check(merged: str | None, unmarked: list[str]) -> str:
  """The short after-resolution check that still catches a lost side: a
  file Git merged cleanly (often one side's test) that the answer changed or
  dropped is listed by name. Paths Git itself reported as conflicted but the
  candidate did not mark (a renamed and edited file's new name) are named
  too, because the answer can match Git's merge there and still drop a side.
  A flag from an older updater has no recorded merge, so it gets no check
  rather than whole-tree diffs."""
  if not merged:
    return ""
  conflicted = (
    "Git's merge also recorded a conflict, with no markers in the candidate, "
    f"at: {', '.join(f'`{path}`' for path in unmarked)}. Usually one side "
    "renamed a file the other edited, or the file is binary, and Git left "
    "one side's bytes there. Treat each as a marked file, and for a rename "
    "read the per-file diffs above under both the old and the new name. "
    "Your answer must carry both sides' changes at the name you keep; "
    "deleting the old name while leaving Git's bytes at the new one drops "
    "a side even when nothing is listed beyond Git's merge. "
  ) if unmarked else ""
  return (
    "Then list what your answer changes beyond "
    f"Git's merge: `git diff --cached --name-status {merged} --`. A path outside "
    "the marked files may be a dropped test or a rename Git followed. "
    "Use the same per-file staged diffs above to compare it with both inputs. "
    "Keep your answer if it preserves both sides' intent. If it does not, "
    "restore the recorded version only if it has no conflict markers and "
    "Git's merge did not record a conflict there (a conflicted binary or "
    "renamed file holds one side's bytes without markers), with "
    f"`git restore --source {merged} --staged --worktree -- <file>`. "
    + conflicted
  )


def _conflict_units_guidance(overlay: dict) -> str:
  """Group a parked merge's conflicts by the local unit that owns them."""
  units = overlay.get("units") or {}
  intents = overlay.get("unit_intent") or {}
  retired = set(overlay.get("retired_prs") or [])
  if not isinstance(units, dict) or not isinstance(intents, dict) or not units:
    return ""
  by_unit: dict[str, list[str]] = {}
  for path, slug in units.items():
    by_unit.setdefault(str(slug), []).append(str(path))
  lines = []
  for slug, paths in sorted(by_unit.items()):
    intent = intents.get(slug) if isinstance(intents.get(slug), dict) else {}
    disposition = str(intent.get("disposition") or "local-only")
    pr = intent.get("pr")
    if disposition == "owner-choice:local":
      advice = "the owner chose to keep this local: preserve it."
    elif pr in retired:
      advice = f"upstream merged #{pr}; keep only what #{pr} lacks."
    elif disposition.startswith("pending-pr"):
      advice = (
        f"its pull request #{pr} is not in this release: keep the local "
        "change unless upstream now covers it."
      )
    else:
      advice = "local-only work: keep its intent."
    lines.append(
      f"- `{slug}` ({intent.get('subject') or 'local change'}): "
      + ", ".join(sorted(paths)) + f". {advice[0].upper()}{advice[1:]}"
    )
  return "Conflicted paths by local unit:\n" + "\n".join(lines) + "\n\n"


async def spawn_platform_conflict_chat(
  db: Session,
  conflict_paths: list[str],
  target_sha: str,
  overlay: dict | None = None,
  *, agent=None, automatic: bool = False,
) -> PlatformConflictResolverChatOut | None:
  """Open a visible agent chat to reconcile the new platform version into
  the checked-out working branch — the platform analogue of a per-app
  update-conflict resolver chat. Reuse is the caller's: the conflict flag
  binds the update's chat (``create_platform_conflict_resolver_chat``)."""
  import uuid

  from app import models, update_chat
  from app.chat_start import start_programmatic_chat_turn
  from app.chat_writer import create_chat
  from app.push import notify_owner

  restoring = bool((overlay or {}).get("restore"))
  title = "Restore saved changes" if restoring else "Resolve platform update conflict"
  owner = db.query(models.Owner).first()
  if owner is None:
    return None
  # Omission uses the background list; an explicit choice is frozen exactly.
  _bg_choice = update_chat.resolve_update_chat_choice(db, agent)
  provider = _bg_choice["provider"]
  agent_settings = _bg_choice["agent_settings"]

  content = _platform_conflict_resolver_message(
    target_sha, conflict_paths, overlay, automatic=automatic,
  )

  chat_id = str(uuid.uuid4())
  chat = create_chat(
    id=chat_id, title=title, messages=[], pending_messages=[],
    provider=provider, agent_settings_json=agent_settings,
    created_by_app_id=None,
  )
  db.add(chat)
  db.commit()

  try:
    started = await start_programmatic_chat_turn(
      chat_id=chat_id,
      title=title,
      content=content,
      provider=provider,
    )
  finally:
    try:
      notify_owner(
        db, owner.id,
        title="Restoring your saved changes" if restoring
        else "Platform update needs conflict resolution",
        body="Your saved changes overlap the running code. Opened a chat to resolve it."
        if restoring else
        "The platform update conflicts with local edits. Opened a chat to resolve it.",
        source_type="platform_conflict", source_id=chat_id,
        target=f"/shell/?chat={chat_id}",
      )
    except Exception:
      pass

  return PlatformConflictResolverChatOut(
    chat_id=chat_id, created=True, started=started,
  )
