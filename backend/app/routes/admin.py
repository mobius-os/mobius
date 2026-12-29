"""Admin / introspection endpoints (service-token-gated).

This module exposes activity-log read endpoints for introspective
mini-apps (the curated `app-reflection` cron agent in particular),
plus state-changing admin POST routes for emitting activity, signing
out everywhere, and restarting the worker. Read/telemetry surfaces stay behind
`get_current_owner`; owner-confirmed lifecycle operations additionally reject
delegated execution bearers so a child cannot stop or replace the host.

The service-token at /data/service-token.txt is a 90-day owner JWT
minted at setup and renewed at startup, so authenticating with it passes the same
check the live shell uses. There is no separate "service-token
principal" — keeping one auth model reduces surface area.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import activity, deployment_control, models, platform_update
from app.database import get_db
from app.deps import (
  get_current_owner, get_current_owner_for_lifecycle_control,
  get_current_owner_for_full_access_control,
  reject_cross_site,
)
from app.restart_util import (
  RestartSourceInvalid,
  prepare_container_cutover,
  restart_this_worker,
  validate_restart_source,
  wait_for_restart_source,
)

# Event names the admin emit endpoint will accept. This is intentionally not
# the complete activity vocabulary: ``app_signal`` has its own app-scoped,
# schema-validated, rate-limited ingest route and must not bypass it through an
# owner-authored generic emit. Read endpoints do not filter on this allowlist.
_KNOWN_EVENTS = {
  "app_open", "app_install", "app_uninstall", "storage_write",
  "cron_outcome", "memory_load", "skill_loaded",
  # In-process emitters that are also safe for a future admin/cron emit.
  "app_error", "chat_sent", "chat_created", "provider_switch",
  "chat_log_read", "slug_collision",
}

router = APIRouter(prefix="/api/admin", tags=["admin"])


def _parse_iso(value: str, label: str) -> datetime:
  """ISO8601 → tz-aware UTC datetime, or 400 with the field name.
  A naive (no-tz) input is treated as UTC — the read endpoint is for
  agents stitching together times from logs and `datetime.now()`,
  both of which produce UTC strings; forcing the caller to remember
  the suffix would be a footgun without any safety benefit."""
  try:
    dt = datetime.fromisoformat(value)
  except ValueError as exc:
    raise HTTPException(400, f"Invalid {label}: {exc}")
  if dt.tzinfo is None:
    dt = dt.replace(tzinfo=timezone.utc)
  return dt


@router.get("/activity")
def read_activity(
  since: str = Query(..., description="ISO8601 lower bound (inclusive)"),
  until: str | None = Query(None, description="ISO8601 upper bound; defaults to now"),
  app_id: int | None = Query(None, description="Filter to one app"),
  _owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Streams the activity log as JSONL within [since, until], optionally
  filtered to one app_id.

  StreamingResponse so a wide time window doesn't buffer the full file
  into memory — the body is generated lazily as the underlying file
  scanner yields events. The response Content-Type is
  `application/x-ndjson` (the conventional MIME for newline-delimited
  JSON) so clients that auto-detect can stream-parse it.

  `since` is required by the ticket (400 if missing); FastAPI's
  `Query(...)` enforces that automatically. `until` defaults to `now`
  inside the handler rather than as a query default so the timestamp
  reflects when the read happened, not when the server started.
  """
  since_dt = _parse_iso(since, "since")
  until_dt = _parse_iso(until, "until") if until else datetime.now(timezone.utc)
  if until_dt < since_dt:
    raise HTTPException(400, "until must be >= since")

  # Finish the current bounded in-memory windows before snapshotting the JSONL
  # sources. Reflection gets isolated errors as well as sustained loops, without
  # requiring a timer or per-response disk writes. Validate first so an invalid
  # read does not itself mutate the activity stream.
  activity.flush_request_errors()

  def _iter():
    for ev in activity.read_events(since_dt, until_dt, app_id=app_id):
      yield json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n"

  return StreamingResponse(_iter(), media_type="application/x-ndjson")


@router.get("/activity/skills")
def read_most_used_skills(
  since: str = Query(..., description="ISO8601 lower bound (inclusive)"),
  until: str | None = Query(None, description="ISO8601 upper bound; defaults to now"),
  _owner: models.Owner = Depends(get_current_owner),
):
  """Returns the most-used skills over [since, until] as a ranked list.

  Aggregates the `skill_loaded` events the runner logs each time the
  agent invokes the Skill tool. The result is a small JSON object
  (`{"skills": [{"skill": ..., "count": ...}, ...]}`) sorted by count
  descending — unlike the raw `/activity` feed this is bounded by the
  number of distinct skills, so it's returned as one JSON document
  rather than a stream.
  """
  since_dt = _parse_iso(since, "since")
  until_dt = _parse_iso(until, "until") if until else datetime.now(timezone.utc)
  if until_dt < since_dt:
    raise HTTPException(400, "until must be >= since")
  return {"skills": activity.most_used_skills(since_dt, until_dt)}


class ActivityEmit(BaseModel):
  """Body shape accepted by POST /api/admin/activity/emit.

  Fields beyond `ev` are passed straight through to log_event — we
  don't constrain shape here (the schema lives in activity.py's
  docstring + the read-side contract). `ts` is optional; emitter
  fills it in if missing.
  """
  ev: str
  ts: str | None = None
  app_id: int | None = None
  # Anything else (slug, source, path, size_delta, job, exit_code,
  # duration_ms, ...) is allowed; pydantic v2's model_config below
  # opens the model to extras so we don't have to enumerate every
  # field for every event type.
  model_config = {"extra": "allow"}


class ContainerReplacementPrepare(BaseModel):
  operation_id: str


class ContainerCutoverPrepare(BaseModel):
  cutover_id: str = Field(pattern=r"^[A-Za-z0-9._:-]{8,160}$")


@router.post("/activity/emit", status_code=204)
def emit_activity_event(
  body: ActivityEmit,
  _csrf: None = Depends(reject_cross_site),
  _owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Lets cron scripts (and the rare server-external caller) record an
  activity event via the API instead of writing to the file directly.

  Routing every emitter through one process lets that process own the
  file handle, the rotation check, and the debounce cache — no
  cross-process flock needed.

  Auth model. The service-token at /data/service-token.txt and the
  interactive owner JWT are the same shape (signed by SECRET_KEY,
  `sub=<username>`, no scope claim) — there is intentionally no
  separate "service principal" today, since Möbius is single-owner
  and adding a second principal type would multiply auth-surface for
  one endpoint. The trade-off: a logged-in owner *could* POST here
  via the browser fetch path and write events. That's accepted
  because:
    - the events are sidecar telemetry, never load-bearing,
    - _KNOWN_EVENTS bounds the vocabulary so a misuse can only emit
      an allowlisted legitimate event type,
    - rotation + 90-day retention bound disk pressure from spam,
    - same-origin CSRF baseline (Sec-Fetch-Site / CORS preflight)
      keeps cross-origin pages from emitting on the owner's behalf.
  If a future use case needs hard service/owner separation (e.g. an
  external probe with audit requirements), mint service tokens with
  an extra `scope: "service"` claim and gate this endpoint on it.

  Storage_write events are intentionally NOT debounced here —
  debounce is a request-handler concern (the storage PUT/DELETE
  handlers already decide whether to emit). External callers that
  want a debounced emit can implement that policy on their side.
  """
  if body.ev not in _KNOWN_EVENTS:
    raise HTTPException(400, f"Unknown event type: {body.ev!r}")
  fields: dict[str, Any] = body.model_dump(exclude_none=True)
  ev = fields.pop("ev")
  activity.log_event(ev, **fields)


@router.post("/sign-out-everywhere", status_code=204)
def sign_out_everywhere(
  _: None = Depends(reject_cross_site),
  owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  """Revokes every outstanding token for the owner in one step.

  Increments owner.token_epoch. Every owner-derived JWT (login,
  app-scoped, agent, service) was stamped with the epoch that was
  current when it was minted, and deps._resolve_owner rejects any token
  whose stamped epoch is now behind — so this single bump strands the
  whole fleet, including the caller's own token and the on-disk
  90-day service token. This is the answer to an exfiltrated token: no
  SECRET_KEY rotation (which would also break encrypted app secrets and the
  CLI credential derivation), just one integer.

  Owner-only via get_current_owner (app tokens are 403'd) so a
  compromised mini-app can't sign the owner out. After this returns,
  the next request on any old token 401s and the frontend clears it
  back to login; the owner signs back in to mint a fresh-epoch token.
  The on-disk service token stays stale until the next server start re-mints
  it (auth.refresh_service_token) or a container update does.
  """
  owner.token_epoch += 1
  db.add(owner)
  db.commit()
  from app.routes.project_documents import recheck_all
  recheck_all()


@router.post(
  "/restart",
  dependencies=[Depends(reject_cross_site)],
)
def restart_server(
  _: models.Owner = Depends(get_current_owner_for_full_access_control),
):
  """Soft restart for the normal Settings surface.

  This owner-auth route is the everyday path for applying backend code/config
  changes. A broken main app is repaired from outside this process.
  """
  wait_for_restart_source()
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


@router.post(
  "/restart/prepare-cutover",
  dependencies=[Depends(reject_cross_site)],
)
async def prepare_external_container_cutover(
  body: ContainerCutoverPrepare,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Park exact live runs for a root-opened Host replacement.

  An owner token alone is insufficient: the frozen root supervisor must first
  publish the matching one-boot challenge.  The response means the app-side
  intent is durable; the Host still has to accept it before replacing the
  container.
  """
  from app.restart_ledger import authorized_cutover_challenge

  if not authorized_cutover_challenge(body.cutover_id):
    raise HTTPException(
      status_code=409,
      detail={
        "code": "cutover_not_open",
        "message": "The Host did not open this container cutover.",
      },
    )
  try:
    return await prepare_container_cutover(body.cutover_id)
  except RuntimeError as exc:
    raise HTTPException(
      status_code=409,
      detail={"code": "cutover_not_prepared", "message": str(exc)},
    ) from exc


@router.get("/rebuild")
async def rebuild_status(
  _: models.Owner = Depends(get_current_owner),
):
  """Read the externally durable container-replacement operation, and apply
  its outcome to the update bound to exactly that operation."""
  try:
    status = await deployment_control.read_rebuild_status()
    await asyncio.to_thread(
      platform_update.reconcile_bound_operation, dict(status),
    )
    return status
  except deployment_control.DeploymentControlError as exc:
    raise HTTPException(
      status_code=exc.status_code,
      detail={"code": exc.code, "message": exc.message},
    ) from exc


@router.delete(
  "/rebuild/request",
  dependencies=[Depends(reject_cross_site)],
)
async def withdraw_host_rebuild_request(
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Withdraw a queued host request the replacement helper never claimed.

  This is the owner's escape when the host path unit is not picking up requests:
  removing the unclaimed request.json lets a retry through. It cannot interrupt
  an in-flight replacement, which has already renamed the request out of the
  inbox. Returns the fresh rebuild status.
  """
  try:
    return await deployment_control.withdraw_unclaimed_host_request()
  except deployment_control.DeploymentControlError as exc:
    raise HTTPException(
      status_code=exc.status_code,
      detail={"code": exc.code, "message": exc.message},
    ) from exc


@router.post(
  "/rebuild/prepare",
  dependencies=[Depends(reject_cross_site)],
  status_code=202,
)
def prepare_container_replacement(
  body: ContainerReplacementPrepare,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Drain active turns before the root-owned host job cuts over.

  The host invokes this from inside the running app container with the existing
  service token. The operation must already be the root-owned current status,
  so an owner request cannot park chats without a matching host replacement.
  """
  try:
    ready_path = deployment_control.replacement_ready_path(body.operation_id)
  except deployment_control.DeploymentControlError as exc:
    raise HTTPException(
      status_code=exc.status_code,
      detail={"code": exc.code, "message": exc.message},
    ) from exc
  return JSONResponse(
    {"status": "draining"},
    status_code=202,
    background=BackgroundTask(restart_this_worker, ready_path),
  )
