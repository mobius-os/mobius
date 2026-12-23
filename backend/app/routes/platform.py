"""Owner-gated platform self-update routes.

Small endpoints behind owner authentication + ``reject_cross_site``:
``GET /status`` (cheap, read-only, fetch-free — drives the Settings "Updates"
line), ``POST /check`` (owner-triggered ``git fetch`` + fresh status, the
on-demand refresh for the "Check for updates" button), ``GET /update-preview``
(an immutable exact-target plan), ``POST /apply`` (apply that reviewed target
and merge it with local edits, or record a conflict),
``GET /update-progress`` (the active Apply or overlay-finish phase),
``POST /overlay-finish`` (the backend-owned finish of a staged resolution),
``POST /conflict-resolver-chat`` (owner-clicked resolver chat), and
``POST /restart`` (owner-confirmed self-restart through the same drained,
supervisor-handled path as the normal Settings restart),
``GET``/``PUT /auto-update`` (the owner's automatic update schedule), and
``GET``/``PUT /channel`` (the release channel this instance follows),
``GET``/``PUT /edit-mode`` (whether the agent may change Möbius itself), and
``GET /version`` with ``GET /version/diff`` (what the instance follows, the
code it runs and its local changes, for Settings' Version row), and
``POST /version/return`` with the ``/version/saved`` routes (save the local
changes and run clean Main or Stable, then list, view, restore or delete the
saved sets). Read failures are
explicit so Settings cannot mistake an unavailable update source for an
up-to-date installation. Conflict resolution
is a separate owner-clicked endpoint so applying an update never silently starts an agent turn.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path as PathParam, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app import (
  auth, deployment_control, launcher_side, models, platform_activation,
  platform_auto_update, platform_edit_mode, platform_update, platform_version,
)
from app.platform_auto_schedule import AutoUpdateSchedule
from app.config import get_settings
from app.update_chat import UpdateAgentChoice
from app.database import SessionLocal, get_db
from app.deps import (
  Principal,
  authorize_current_owner_detached,
  get_current_owner, get_current_owner_for_lifecycle_control,
  get_current_owner_for_full_access_control, get_owner_principal,
  reject_cross_site, require_installation_owner_control, require_owner_input_principal,
)
from app.platform_update import (
  PlatformApplyResult, PlatformConflictResolverChatOut, PlatformStatus,
  PlatformUpdateError, PlatformUpdatePreview, PlatformUpdateProgress,
)
from app.restart_util import (
  RestartSourceInvalid,
  restart_this_worker,
  validate_restart_source,
)

log = logging.getLogger("mobius.platform")

router = APIRouter(prefix="/api/platform", tags=["platform"])


_PLAN_ERROR_MESSAGES = {
  "prepared_update_swapped": (
    "This update is already in place. Finish it instead of cancelling it."
  ),
  "finish_update_first": (
    "Another update is not finished yet. Finish it in Settings before starting a new one."
  ),
  **platform_update.SOURCE_REFUSAL_MESSAGES,
  "update_plan_stale": (
    "Möbius changed since this preview. Refresh and review the update again."
  ),
  "update_plan_invalid": (
    "This update review is no longer valid. Refresh it and try again."
  ),
  "update_plan_target_missing": (
    "The reviewed release source is unavailable. Refresh and try again shortly."
  ),
  "image_release_source_unavailable": (
    "The official image is published, but its source revision could not be "
    "verified yet. Try again shortly."
  ),
  "image_release_invalid": (
    "The official image returned an invalid release identity. Try again later."
  ),
  "image_rebuild_required": (
    "This update needs a system replacement. Return to the review and use "
    "its update action so Möbius can keep the source and running system together."
  ),
  "update_operation_bound": (
    "A container replacement for this update is still under way. Wait for it "
    "to finish before cancelling."
  ),
  "replay_conflict_must_finish": (
    "Finish merging your recent edits into this update; dropping them now "
    "would lose the way back to the previous version."
  ),
  "update_not_settling": (
    "This update is no longer waiting for confirmation. Refresh Settings."
  ),
  "platform_update_in_progress": (
    "Möbius is finishing another update task. Wait a moment, then review again."
  ),
  "channel_switch_update_in_progress": (
    "An update is in progress. Finish or cancel it before changing the release channel."
  ),
  "channel_switch_replacement_in_progress": (
    "A container replacement is queued or running. Wait for it to end before "
    "changing the release channel."
  ),
  "release_record_failed": (
    "The release this check found could not be recorded. Try the check again."
  ),
  "channel_switch_busy": (
    "Möbius is busy with an update task. Wait a moment, then choose the channel again."
  ),
  "stable_channel_not_hosted": (
    "Stable releases are not available on hosted Möbius yet."
  ),
  # Return, Restore and Delete of saved changes; each refusal changed nothing.
  "local_changes_busy": (
    "Möbius is busy with an update task. Wait a moment, then try again; nothing was changed."
  ),
  "local_changes_update_in_progress": (
    "An update is in progress. Finish or cancel it first; nothing was changed."
  ),
  "local_changes_replacement_in_progress": (
    "A container replacement is queued or running. Wait for it to end; nothing was changed."
  ),
  "local_changes_unfinished_merge": (
    "Möbius's source has an unfinished merge. Ask an agent to finish it first; nothing was changed."
  ),
  "local_changes_recovery_owed": (
    "An earlier change to Möbius's code did not finish. Restart Möbius so it "
    "can put the previous code back first; nothing was changed."
  ),
  "local_changes_staged_version": (
    "A file has a staged version that differs from the file itself, which "
    "saved changes can't keep. Ask an agent to commit or unstage it, then "
    "try again; nothing was changed."
  ),
  "local_changes_nested_checkout": (
    "A Git folder inside Möbius has no commits yet, so it can't be saved. "
    "Commit or remove it, then try again; nothing was changed."
  ),
  "resolver_nested_checkout": (
    "A Git folder was made inside the copy where the conflict is resolved, "
    "and finishing or cancelling would delete that copy. Move the folder out, "
    "then try again; nothing was changed."
  ),
  "local_changes_unreadable": (
    "Möbius could not read its local changes. Try again; nothing was changed."
  ),
  "local_changes_checkout_refused": (
    "Möbius stopped before it changed anything, so your changes are as they were. "
    "A file may have changed while it worked; try again."
  ),
  "version_changed": (
    "Your changes moved since you opened this. Review them again; nothing was changed."
  ),
  "saved_changes_full": (
    "You already have 10 saved sets. Delete one first; nothing was changed."
  ),
  "return_stable_newer": (
    "Stable takes over when a release includes this version. Going back to an "
    "older Stable would need a database downgrade, which Möbius never does."
  ),
  "return_unavailable": (
    "The version this Möbius runs is not known yet. Check for updates, then try again."
  ),
  "return_nothing_to_save": "There are no local changes to save.",
  "return_rolled_back": (
    "The clean version did not pass its startup check, so Möbius put your "
    "changes back as they were. Nothing was lost."
  ),
  "return_incomplete": (
    "Returning could not finish. Your changes are kept in Saved changes; "
    "restart Möbius so it can recover."
  ),
  "saved_changes_missing": "These saved changes no longer exist. Refresh Settings.",
  "saved_changes_in_use": (
    "These saved changes are being restored. Finish or cancel the restore first."
  ),
  "restore_rolled_back": (
    "The restored changes did not pass the startup check, so nothing changed. "
    "Your saved changes are kept."
  ),
  "restore_incomplete": (
    "Restoring could not finish. Your saved changes are kept; restart Möbius "
    "so it can recover."
  ),
}


def _plan_error_detail(exc: PlatformUpdateError) -> dict[str, str]:
  code = str(exc)
  return {
    "code": code,
    "message": _PLAN_ERROR_MESSAGES.get(
      code,
      "This update could not be verified. Refresh it and try again.",
    ),
  }


class PlatformApplyIn(BaseModel):
  """The immutable update plan returned by ``GET /update-preview``."""

  plan_id: str = Field(min_length=64, max_length=64)
  current_sha: str = Field(min_length=40, max_length=64)
  target_sha: str = Field(min_length=40, max_length=64)
  image_digest: str | None = Field(
    default=None,
    pattern=r"^sha256:[0-9a-f]{64}$",
  )


async def _owner_status(read_status, *, stall: bool = True, **kwargs) -> PlatformStatus:
  """Status for Settings: Cancel is offered only when cancelling can succeed,
  decided before the stall view, whose actions depend on it.

  The updater alone cannot tell whether a bound replacement ended; the
  deployment controller can.
  """
  status = await asyncio.to_thread(read_status, **kwargs)
  pending = status.get("unfinished_update")
  if (
    pending and pending["cancellable"]
    and await deployment_control.bound_replacement_may_run()
  ):
    status["unfinished_update"] = {**pending, "cancellable": False}
  if not stall:
    return status

  def with_stall() -> PlatformStatus:
    with SessionLocal() as db:
      return platform_update.with_update_stall(db, status)

  return await asyncio.to_thread(with_stall)


@router.get("/status")
async def get_platform_status(
  _: str = Depends(authorize_current_owner_detached),
) -> PlatformStatus:
  """Read-only update availability for Settings. Railway resolves its published
  GHCR release identity, reusing one verified within
  ``RECENT_RELEASE_MAX_AGE_SECONDS`` (``POST /check`` always looks it up
  live); self-hosting remains a cheap local read. A managed release lookup
  failure is explicit so Settings never calls an unknown release current.
  Local Git diagnostic failures are equally explicit. Authentication releases
  its database session before the release lookup and Git reads begin.

  Does NOT clear the restart flag here: a restart-needed set by an owner Apply
  must persist (the running uvicorn still has the old code) until an actual boot
  reconcile clears it. Clearing on ancestry alone would drop it in the SAME stale
  process the moment the on-disk tree looks reconciled."""
  try:
    if platform_activation.deployment_kind() == "railway":
      release = await deployment_control.recent_official_release()
      return await _owner_status(
        platform_update.platform_status, target_sha=release["build_sha"],
      )
    return await _owner_status(platform_update.platform_status)
  except deployment_control.DeploymentControlError as exc:
    raise HTTPException(
      status_code=exc.status_code,
      detail={"code": exc.code, "message": exc.message},
    ) from exc
  except Exception as exc:
    log.warning("platform status failed: %r", exc)
    raise HTTPException(
      status_code=503,
      detail={
        "code": "platform_status_unavailable",
        "message": "Could not check update status. Try again.",
      },
    ) from exc


@router.post("/check", dependencies=[Depends(reject_cross_site)])
async def check_platform_updates(
  _: str = Depends(authorize_current_owner_detached),
) -> PlatformStatus:
  """Owner-triggered "Check for updates": fetch origin, then return the fresh
  availability. `GET /status` is fetch-free (cheap), so this is the on-demand
  refresh: it always asks the account service live, which also refreshes the
  release passive status reads reuse. A failed check is a 503 so Settings
  cannot mistake stale tracking data for an authoritative "No updates found"
  result."""
  try:
    if platform_activation.deployment_kind() == "railway":
      release = await deployment_control.latest_official_release()
      return await _owner_status(
        platform_update.check_for_updates, stall=False,
        target_sha=release["build_sha"],
      )
    return await _owner_status(platform_update.check_for_updates, stall=False)
  except deployment_control.DeploymentControlError as exc:
    raise HTTPException(
      status_code=exc.status_code,
      detail={"code": exc.code, "message": exc.message},
    ) from exc
  except platform_update.PlatformUpdateError as exc:
    raise HTTPException(status_code=503, detail=_plan_error_detail(exc)) from exc
  except Exception as exc:
    log.warning("platform check failed: %r", exc)
    raise HTTPException(
      status_code=503,
      detail="Could not reach the platform update source.",
    )


@router.get("/update-preview")
async def get_platform_update_preview(
  intent: Literal["update", "finish"] = "update",
  _: models.Owner = Depends(get_current_owner),
) -> PlatformUpdatePreview:
  """Read-only preview of the incoming platform update, for the Settings review
  step the owner sees before Apply. Railway may fetch the exact source object
  named by GHCR, but never mutates the served branch or working tree. Missing
  release source and local read failures are explicit; neither means that
  there is nothing to update."""
  try:
    if intent == "finish":
      prepared = await asyncio.to_thread(platform_update.prepared_update_preview)
      if prepared is not None:
        return prepared
      target_sha = await asyncio.to_thread(deployment_control.applied_release_sha)
      image_digest = None
      if platform_activation.deployment_kind() == "railway":
        image_digest = await deployment_control.applied_release_digest(target_sha)
      preview = await asyncio.to_thread(
        platform_update.platform_update_preview,
        target_sha=target_sha,
        image_digest=image_digest,
      )
      # Source can change while a managed digest is being looked up. Finish
      # must still be completion-only in the immutable preview's own snapshot.
      if preview["available"]:
        raise platform_update.PlatformUpdateError("update_plan_stale")
      return preview
    if platform_activation.deployment_kind() == "railway":
      release = await deployment_control.latest_official_release()
      return await asyncio.to_thread(
        platform_update.platform_update_preview,
        target_sha=release["build_sha"],
        image_digest=release["image_digest"],
      )
    return await asyncio.to_thread(platform_update.platform_update_preview)
  except deployment_control.DeploymentControlError as exc:
    raise HTTPException(
      status_code=exc.status_code,
      detail={"code": exc.code, "message": exc.message},
    ) from exc
  except platform_update.PlatformUpdateError as exc:
    raise HTTPException(status_code=503, detail=_plan_error_detail(exc)) from exc
  except Exception as exc:
    log.warning("platform update-preview failed: %r", exc)
    raise HTTPException(
      status_code=503,
      detail={
        "code": "platform_preview_unavailable",
        "message": "Could not prepare the update review. Try again.",
      },
    ) from exc


@router.get("/update-preview/file-diff")
async def get_platform_update_file_diff(
  base: str = Query(pattern=r"^[0-9a-f]{40}$"),
  target: str = Query(pattern=r"^[0-9a-f]{40}$"),
  path: str = Query(min_length=1, max_length=4096),
  _: str = Depends(authorize_current_owner_detached),
) -> platform_update.PlatformFileDiff:
  """One file's diff from a reviewed update whose combined diff was cut short,
  loaded when the owner opens that file in the review."""
  try:
    return await asyncio.to_thread(
      platform_update.preview_file_diff, base=base, target=target, path=path,
    )
  except platform_update.PlatformUpdateError as exc:
    raise HTTPException(status_code=409, detail=_plan_error_detail(exc)) from exc
  except Exception as exc:
    log.warning("platform update file diff failed: %r", exc)
    raise HTTPException(
      status_code=503,
      detail={
        "code": "platform_preview_unavailable",
        "message": "Couldn’t load this file’s changes. Try again.",
      },
    ) from exc


@router.get("/update-progress")
async def get_platform_update_progress(
  _: models.Owner = Depends(get_current_owner),
) -> PlatformUpdateProgress:
  """Observable phase of the active or most recent owner-triggered Apply."""
  return platform_update.current_update_progress()


@router.post("/apply", dependencies=[Depends(reject_cross_site)])
async def apply_platform_update(
  request: PlatformApplyIn,
  db: Session = Depends(get_db),
  _: models.Owner = Depends(get_current_owner_for_full_access_control),
) -> PlatformApplyResult:
  """Apply exactly the release represented by the reviewed immutable plan."""
  try:
    return await platform_update.apply_platform_update(
      db,
      plan_id=request.plan_id,
      current_sha=request.current_sha,
      target_sha=request.target_sha,
      image_digest=request.image_digest,
    )
  except PlatformUpdateError as exc:
    # A known, recoverable precondition failure (offline fetch, not a clone) —
    # tell the UI plainly; the instance is untouched.
    raise HTTPException(status_code=409, detail=_plan_error_detail(exc)) from exc


@router.post(
  "/rebuild",
  dependencies=[Depends(reject_cross_site)],
  status_code=202,
)
async def rebuild_reviewed_platform_update(
  request: PlatformApplyIn,
  db: Session = Depends(get_db),
  owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Rebuild the container for the reviewed update target.

  Railway pins the exact GHCR image (digest required); self-hosted applies the
  reviewed source in place, then rebuilds the matching ``sha-<target>`` image.
  Per-deployment preconditions (including Railway's digest) are enforced in
  ``deployment_control.request_reviewed_rebuild``. The body is that function's
  return: a ``RebuildStatus`` once the replacement is queued/started, or the
  ``PlatformApplyResult`` (``state`` conflict/rolled_back) when the in-place
  source apply stopped short and nothing was rebuilt.
  """
  # The Host controller drains the live server with the on-disk service token,
  # which is otherwise minted only at setup or boot. Re-mint it from this
  # owner's current epoch so an expired or signed-out token cannot fail the
  # cutover after the source was already applied.
  try:
    await asyncio.to_thread(
      auth.write_service_token, owner.username, owner.token_epoch,
    )
  except OSError as exc:
    log.warning("Could not refresh the service token: %s", exc)
    raise HTTPException(status_code=503, detail={
      "code": "controller_auth_unavailable",
      "message": "The Host controller credential could not be refreshed.",
    }) from exc
  try:
    return await deployment_control.request_reviewed_rebuild(
      db=db,
      plan_id=request.plan_id,
      current_sha=request.current_sha,
      target_sha=request.target_sha,
      image_digest=request.image_digest,
    )
  except platform_update.PlatformUpdateError as exc:
    raise HTTPException(status_code=409, detail=_plan_error_detail(exc)) from exc
  except deployment_control.DeploymentControlError as exc:
    raise HTTPException(
      status_code=exc.status_code,
      detail={"code": exc.code, "message": exc.message},
    ) from exc


@router.post("/park-for-agent", dependencies=[Depends(reject_cross_site)])
async def park_platform_update_for_agent(
  request: PlatformApplyIn,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
) -> platform_update.UnfinishedUpdate:
  """Park a reviewed, blocked update on a frozen copy for its resolver chat."""
  try:
    return await asyncio.to_thread(
      platform_update.park_update_for_agent,
      plan_id=request.plan_id,
      current_sha=request.current_sha,
      target_sha=request.target_sha,
      image_digest=request.image_digest,
    )
  except PlatformUpdateError as exc:
    raise HTTPException(status_code=409, detail=_plan_error_detail(exc)) from exc


@router.delete(
  "/unfinished-update",
  dependencies=[Depends(reject_cross_site)],
  status_code=204,
)
async def cancel_unfinished_platform_update(
  _: models.Owner = Depends(get_current_owner_for_full_access_control),
) -> None:
  """Drop an update that has not been swapped in; the live checkout never changed."""
  try:
    # A replacement that already ended must not keep the update bound.
    await deployment_control.release_ended_binding()
    await asyncio.to_thread(platform_update.cancel_unfinished_update)
  except deployment_control.DeploymentControlError as exc:
    raise HTTPException(
      status_code=exc.status_code, detail={"code": exc.code, "message": exc.message},
    ) from exc
  except PlatformUpdateError as exc:
    raise HTTPException(status_code=409, detail=_plan_error_detail(exc)) from exc


@router.post(
  "/unfinished-update/keep",
  dependencies=[Depends(reject_cross_site)],
  status_code=204,
)
async def keep_settling_platform_update(
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
) -> None:
  """Keep a settling update whose container replacement can no longer be
  confirmed: the owner's explicit decision when the controller is unavailable."""
  try:
    await deployment_control.keep_settling_update()
  except deployment_control.DeploymentControlError as exc:
    raise HTTPException(
      status_code=exc.status_code, detail={"code": exc.code, "message": exc.message},
    ) from exc


class PlatformOverlayFinishIn(BaseModel):
  """The release whose parked resolution the caller has staged."""

  target_sha: str = Field(pattern=r"^[0-9a-f]{40,64}$")
  # Run a failed finish of this exact answer again. Without it, repeating a
  # request returns the recorded operation instead of running it twice.
  retry_operation_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


@router.post(
  "/overlay-finish",
  dependencies=[Depends(reject_cross_site)],
  status_code=202,
)
async def finish_platform_overlay_update(
  request: PlatformOverlayFinishIn,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
) -> PlatformUpdateProgress:
  """Start or join the backend-owned finish of a staged parked resolution.

  Answers once the operation is admitted; its phases and outcome follow in
  ``GET /update-progress`` under the returned ``plan_id``. A refused request
  (stale or unstaged answer, another update running) changes nothing.
  """
  try:
    return await platform_update.finish_platform_overlay_update(
      target_sha=request.target_sha,
      retry_operation_id=request.retry_operation_id,
    )
  except PlatformUpdateError as exc:
    code = str(exc)
    detail = (
      {"code": code, "message": (
        "Another platform update task is running. Nothing changed: repeat "
        "this same request shortly, and it joins this finish if it is the "
        "one running."
      )} if code == "platform_update_in_progress"
      else _plan_error_detail(exc) if code in _PLAN_ERROR_MESSAGES
      # The resolver acts on the precise refusal: which file, which stage.
      else {"code": "overlay_finish_refused", "message": code}
    )
    raise HTTPException(status_code=409, detail=detail) from exc


class ConflictResolverChatIn(BaseModel):
  # Resume a stalled resolver: start its bound chat again, or open a new one.
  resume: bool = False
  agent: UpdateAgentChoice | None = None


@router.post("/conflict-resolver-chat", dependencies=[Depends(reject_cross_site)])
async def create_platform_conflict_resolver_chat(
  request: ConflictResolverChatIn | None = None,
  db: Session = Depends(get_db),
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
) -> PlatformConflictResolverChatOut:
  """Create or return the resolver chat for a recorded platform update conflict."""
  try:
    if request is not None and request.resume:
      if request.agent is not None:
        return await platform_update.resume_platform_conflict_resolver(
          db, agent=request.agent,
        )
      return await platform_update.resume_platform_conflict_resolver(db)
    if request is not None and request.agent is not None:
      return await platform_update.create_platform_conflict_resolver_chat(
        db, agent=request.agent,
      )
    return await platform_update.create_platform_conflict_resolver_chat(db)
  except PlatformUpdateError as exc:
    raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/restart", dependencies=[Depends(reject_cross_site)])
def restart_platform(
  _: models.Owner = Depends(get_current_owner_for_full_access_control),
) -> JSONResponse:
  """Owner-confirmed restart to finish an update. Sends the response, then
  drains and asks the container supervisor to rerun the boot in place, so it
  starts with the new code (force-exit fallback)."""
  return _restarting_response()


def _restarting_response() -> JSONResponse:
  try:
    validate_restart_source()
  except RestartSourceInvalid as exc:
    raise HTTPException(
      status_code=409,
      detail={**exc.detail, "code": "platform_source_invalid", "message": str(exc)},
    ) from exc
  return JSONResponse(
    {"status": "restarting"},
    background=BackgroundTask(restart_this_worker),
  )


@router.get("/auto-update")
async def get_automatic_updates(
  _: models.Owner = Depends(get_current_owner),
) -> platform_auto_update.AutoUpdateView:
  """The automatic update schedule, and its next and last run."""
  return await asyncio.to_thread(platform_auto_update.view)


@router.put("/auto-update", dependencies=[Depends(reject_cross_site)])
async def save_automatic_updates(
  schedule: AutoUpdateSchedule,
  _: models.Owner = Depends(get_current_owner_for_full_access_control),
) -> platform_auto_update.AutoUpdateView:
  """Save the schedule. Turning it on lets Möbius apply updates by itself, so
  it needs the same access as Apply."""
  await asyncio.to_thread(platform_auto_update.save_schedule, schedule)
  return await asyncio.to_thread(platform_auto_update.view)


class ReleaseChannelChoice(BaseModel):
  channel: Literal["main", "stable"]


class ReleaseChannelOut(BaseModel):
  # None: the saved choice cannot be read. Nothing is offered until the owner
  # chooses again, which rewrites it.
  channel: Literal["main", "stable"] | None


@router.get("/channel")
async def get_release_channel(
  _: models.Owner = Depends(get_current_owner),
) -> ReleaseChannelOut:
  """The release channel this instance follows; Main unless the owner chose."""
  return ReleaseChannelOut(
    channel=await asyncio.to_thread(platform_update.followed_channel),
  )


@router.put("/channel", dependencies=[Depends(reject_cross_site)])
async def choose_release_channel(
  choice: ReleaseChannelChoice,
  _: models.Owner = Depends(get_current_owner_for_full_access_control),
) -> ReleaseChannelChoice:
  """Record the channel. It decides which releases Möbius may install, so it
  needs the same access as Apply. Nothing is installed or checked here: the
  owner's next check, or the next scheduled run, follows the new channel."""
  try:
    await asyncio.to_thread(platform_update.set_release_channel, choice.channel)
  except PlatformUpdateError as exc:
    raise HTTPException(status_code=409, detail=_plan_error_detail(exc)) from exc
  return choice


class EditMode(BaseModel):
  agent_may_change_mobius: bool


@router.get("/edit-mode")
async def get_edit_mode(_: models.Owner = Depends(get_current_owner)) -> EditMode:
  """Whether the agent may change Möbius itself (``platform_edit_mode``)."""
  return EditMode(
    agent_may_change_mobius=await asyncio.to_thread(platform_edit_mode.agent_may_change_mobius),
  )


@router.put("/edit-mode", dependencies=[Depends(reject_cross_site)])
async def save_edit_mode(
  choice: EditMode, principal: Principal = Depends(get_owner_principal),
) -> EditMode:
  """Save the switch. Only the owner's own input sets it: an agent's or
  helper's token is refused, so the agent can never turn it on itself, and a
  shared-browser guest cannot decide it for the owner."""
  require_owner_input_principal(principal)
  require_installation_owner_control(principal)
  await asyncio.to_thread(
    platform_edit_mode.set_agent_may_change_mobius, choice.agent_may_change_mobius,
  )
  return choice


@router.get("/version")
async def get_platform_version(
  _: str = Depends(authorize_current_owner_detached),
) -> platform_version.VersionView:
  """The channel, the running version and the size of the local changes.
  Fetch-free: it compares with the release the last check recorded."""
  try:
    return await asyncio.to_thread(platform_version.version_view)
  except Exception as exc:
    log.warning("platform version failed: %r", exc)
    raise HTTPException(status_code=503, detail={
      "code": "platform_version_unavailable",
      "message": "Could not read the running version. Try again.",
    }) from exc


@router.get("/version/diff")
async def get_platform_version_diff(
  head: str = Query(pattern=r"^[0-9a-f]{40}$"),
  comparison: str = Query(pattern=r"^[0-9a-f]{40}$"),
  tree: str = Query(pattern=r"^[0-9a-f]{40}$"),
  _: str = Depends(authorize_current_owner_detached),
) -> platform_version.VersionDiff:
  """The local changes ``GET /version`` summarized, as a file list and one
  bounded unified diff. Refused when the code moved since that summary,
  uncommitted files included."""
  try:
    return await asyncio.to_thread(
      platform_version.version_diff, head=head, comparison=comparison, tree=tree,
    )
  except platform_version.VersionSnapshotChanged as exc:
    raise HTTPException(status_code=409, detail={
      "code": "version_changed",
      "message": "Möbius changed since these changes were read.",
    }) from exc
  except Exception as exc:
    log.warning("platform version diff failed: %r", exc)
    raise HTTPException(status_code=503, detail={
      "code": "platform_version_unavailable",
      "message": "Could not show the local changes. Try again.",
    }) from exc


class ReturnIn(BaseModel):
  """The local changes summary the owner read (``GET /version``)."""

  head: str = Field(pattern=r"^[0-9a-f]{40}$")
  comparison: str = Field(pattern=r"^[0-9a-f]{40}$")
  tree: str = Field(pattern=r"^[0-9a-f]{40}$")


_SAVED_NAME = r"^saved-[0-9]{8}T[0-9]{12}Z-(main|stable)-[0-9a-f]{8}$"


def _saved_changes_error(exc: PlatformUpdateError) -> HTTPException:
  status = 404 if str(exc) == "saved_changes_missing" else 409
  return HTTPException(status_code=status, detail=_plan_error_detail(exc))


@router.post("/version/return", dependencies=[Depends(reject_cross_site)])
async def return_to_release(
  request: ReturnIn,
  _: models.Owner = Depends(get_current_owner_for_full_access_control),
) -> platform_update.ReturnResult:
  """Save the local changes the owner read as one saved set, then run the
  official version they were made on. It changes the running source like
  Apply, so it needs the same access."""
  try:
    return await asyncio.to_thread(
      platform_update.return_to_release,
      head=request.head, comparison=request.comparison, tree=request.tree,
    )
  except PlatformUpdateError as exc:
    raise _saved_changes_error(exc) from exc


@router.get("/version/saved")
async def list_saved_changes(
  _: models.Owner = Depends(get_current_owner),
) -> list[platform_update.SavedChangeSet]:
  """The saved sets, newest first, with what restoring each would do now."""
  try:
    return await asyncio.to_thread(platform_update.saved_change_sets)
  except Exception as exc:
    log.warning("saved changes failed: %r", exc)
    raise HTTPException(status_code=503, detail={
      "code": "saved_changes_unavailable",
      "message": "Could not read the saved changes. Try again.",
    }) from exc


@router.get("/version/saved/{name}/diff")
async def saved_changes_diff(
  name: str = PathParam(pattern=_SAVED_NAME),
  _: models.Owner = Depends(get_current_owner),
) -> dict:
  """One saved set as a file list and one bounded diff from where it was made."""
  try:
    return await asyncio.to_thread(platform_update.saved_change_diff, name)
  except PlatformUpdateError as exc:
    raise _saved_changes_error(exc) from exc


@router.post("/version/saved/{name}/restore", dependencies=[Depends(reject_cross_site)])
async def restore_saved_changes(
  name: str = PathParam(pattern=_SAVED_NAME),
  _: models.Owner = Depends(get_current_owner_for_full_access_control),
) -> platform_update.RestoreResult:
  """Put a saved set back on top of the running code. A conflict parks for
  the update resolver; the saved set is kept either way."""
  try:
    return await asyncio.to_thread(platform_update.restore_saved_changes, name)
  except PlatformUpdateError as exc:
    raise _saved_changes_error(exc) from exc


@router.delete(
  "/version/saved/{name}", dependencies=[Depends(reject_cross_site)], status_code=204,
)
async def delete_saved_changes(
  name: str = PathParam(pattern=_SAVED_NAME),
  _: models.Owner = Depends(get_current_owner_for_full_access_control),
) -> None:
  """Delete one saved set for good."""
  try:
    await asyncio.to_thread(platform_update.delete_saved_changes, name)
  except PlatformUpdateError as exc:
    raise _saved_changes_error(exc) from exc


class LauncherSideOut(BaseModel):
  available: bool
  side: Literal["production", "staging"]


class LauncherSideChoice(BaseModel):
  side: Literal["production", "staging"]


@router.get("/launcher-side", response_model=LauncherSideOut)
def launcher_side_status(
  _: models.Owner = Depends(get_current_owner),
) -> LauncherSideOut:
  """Whether this instance has a staging launcher, and the side it runs on."""
  side = launcher_side.boot_side()
  return LauncherSideOut(available=side.available, side=side.side)


@router.post("/launcher-side", dependencies=[Depends(reject_cross_site)])
def choose_launcher_side(
  choice: LauncherSideChoice,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
) -> JSONResponse:
  """Record the side for the next boot and restart into it.

  The launcher address is read once at start, so the choice takes a restart.
  It picks the account service this instance trusts, which is the owner's
  decision alone: Full access may restart, but not choose this.
  """
  # Production stays choosable, so a choice left from removed staging
  # variables can always be cleared.
  if choice.side == launcher_side.STAGING and not launcher_side.boot_side().available:
    raise HTTPException(status_code=409, detail="No staging launcher is configured.")
  # Refuse first: a recorded choice with no restart would surprise a later one.
  response = _restarting_response()
  launcher_side.choose_side(choice.side, Path(get_settings().data_dir))
  return response
