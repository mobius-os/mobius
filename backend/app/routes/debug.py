"""Debug and observability endpoints.

Provides structured access to chat logs, active SDK runtimes (Claude +
Codex), starting state, and broadcast state.  All endpoints require
authentication.  The agent uses these when debugging issues instead of
ad-hoc debug endpoints.
"""

import logging
import os
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import models, sleep_meter
from app.allocator import allocator_status
from app.broadcast import (
  broadcast_memory_diagnostics,
  get_all_active_broadcasts,
)
from app.browser_profiles import browser_profile_status
from app.cache_inventory import cache_inventory
from app.chat import active_sink_memory_diagnostics
from app.chat_writer import writer_memory_diagnostics
from app.config import get_settings
from app.database import database_pool_snapshot, get_db
from app.deps import Principal, get_current_owner, get_owner_principal, reject_cross_site
from app.text_util import elide
from app.memory_observability import (
  allocation_report,
  gc_diagnostics,
  memory_map_summary,
  memory_status,
  process_inventory,
)
from app.questions import question_memory_diagnostics
from app.resource_pressure import resource_status
from app.runner_registry import RunnerKind, registry
from app.secure_inputs import secure_input_memory_diagnostics
from app.stack_sampler import ProfileInProgress, sample_thread_stacks

router = APIRouter(prefix="/api/debug", tags=["debug"])
_log = logging.getLogger(__name__)

# Path to the flag file written by entrypoint.sh when the SECRET_KEY changed
# between boots. Backend checks for this on startup and surfaces it in
# /api/debug/status so operators know all outstanding JWTs were invalidated.
# The file contains the ISO timestamp of the detection; it is cleared by
# entrypoint.sh on the next boot where the key is stable.
_SECRET_KEY_CHANGED_FLAG = Path(
  os.environ.get("DATA_DIR", "/data")
) / ".secret-key-changed"


def _runtime_memory_ownership(*, include_payloads: bool = True) -> dict:
  """Cheap cardinality/payload diagnostics from each long-lived owner."""
  report = {
    "runner_handles": {
      kind.value: len(registry.handles_by_kind(kind))
      for kind in RunnerKind
    },
    "starting_chats": len(registry.starting_chat_ids()),
    "broadcasts": broadcast_memory_diagnostics(
      include_payloads=include_payloads,
    ),
    "active_sinks": active_sink_memory_diagnostics(
      include_payloads=include_payloads,
    ),
    "writer": writer_memory_diagnostics(),
    "questions": question_memory_diagnostics(),
    "secure_inputs": secure_input_memory_diagnostics(),
  }
  report["payload_sizing"] = {
    "included": include_payloads,
    **(
      {}
      if include_payloads
      else {
        "omitted": True,
        "detail_url": "/api/debug/memory",
      }
    ),
  }
  return report


@router.get("/status")
def debug_status(
  request: Request,
  _owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Returns active agent runtimes, broadcasts, and starting state.

  `active_sdk_clients` and `active_sdk_sessions` list the SDK-backed
  runtimes (Claude via claude-agent-sdk, Codex via openai-codex).
  Completion monitors should treat a chat as "running" if it appears
  in `active_sdk_clients`, `active_sdk_sessions`, or `starting`.

  `reconciliation_failed` is True when the startup chat reconciliation
  step threw an exception. A failed reconciliation means interrupted
  chats may still show as "running" in the UI after a crash — the
  operator should investigate and restart. The field is absent (or
  False) when reconciliation succeeded.

  Runtime payload sizing is deliberately omitted from this cheap endpoint.
  The response says so under ``runtime_memory.payload_sizing`` and points to
  ``/api/debug/memory``; query options do not turn the status probe into the
  detailed report.
  """
  sdk_clients = [
    {"chat_id": handle.chat_id}
    for handle in registry.handles_by_kind(RunnerKind.CLAUDE_SDK)
  ]
  sdk_sessions = [
    {"chat_id": handle.chat_id}
    for handle in registry.handles_by_kind(RunnerKind.CODEX_SDK)
  ]

  broadcasts = []
  for bc in get_all_active_broadcasts():
    broadcasts.append({
      "chat_id": bc.chat_id,
      "running": bc.running,
      "event_count": len(bc.event_log),
      "subscriber_count": len(bc.subscribers),
    })

  # app.state.reconciliation_failed is set by lifespan() when the
  # startup reconciliation throws. Absent (getattr default False)
  # when reconciliation succeeded so the field is stable to check.
  reconciliation_failed = getattr(request.app.state, "reconciliation_failed", False)

  # Provider-limit parks (design §2.4). A parked chat has NO live handle and
  # NO broadcast — its turn ended — so it appears in none of the lists above;
  # this is the surface that makes a park observable (the same fields the
  # reset sweep keys on). Empty list when nothing is parked.
  parked_runs = [
    {
      "chat_id": run.chat_id,
      "run_id": run.id,
      # Distinguish an untouched park from an opted-in park whose automatic
      # continuation is still waiting/retrying. Without this, operators cannot
      # tell whether the reset sweep has claimed the row at all.
      "status": run.status,
      "parked_until": (
        run.parked_until.isoformat() if run.parked_until else None
      ),
      "park_reason": run.park_reason,
    }
    for run in (
      db.query(models.ChatRun)
      .filter(models.ChatRun.status.in_(models.CONTINUATION_RUN_STATUSES))
      # id.asc() tiebreak keeps the listing stable across reads when two
      # rows share a started_at (same rationale as the latest-run probe in
      # chat._parked_until_for_chat).
      .order_by(models.ChatRun.started_at.asc(), models.ChatRun.id.asc())
      .all()
    )
  ]

  result = {
    "active_sdk_clients": sdk_clients,
    "active_sdk_sessions": sdk_sessions,
    "starting": list(registry.starting_chat_ids()),
    "broadcasts": broadcasts,
    "parked_runs": parked_runs,
    "database_pool": database_pool_snapshot(),
  }
  try:
    from app.frontend_watcher import watcher_health
    result["frontend_watcher"] = watcher_health()
  except Exception:
    result["frontend_watcher"] = {"status": "unavailable", "running": False}
  result["allocator"] = allocator_status()
  result["browser_profiles"] = browser_profile_status()
  # These are on-demand /proc reads plus bounded owner counters. Nothing
  # samples continuously merely because observability exists.
  memory = memory_status()
  result["memory"] = memory
  result["resources"] = resource_status(
    get_settings().data_dir,
    memory=memory["cgroup"],
  )
  result["runtime_memory"] = _runtime_memory_ownership(include_payloads=False)
  try:
    from app.public_app_transport import public_app_usage_snapshot
    result["public_apps"] = public_app_usage_snapshot()
  except Exception:
    result["public_apps"] = {}
  if reconciliation_failed:
    result["reconciliation_failed"] = True

  # Surface the SECRET_KEY drift flag written by entrypoint.sh.
  # Present (with the detection timestamp as a string) when the key changed
  # between boots; absent when the key is stable. Lets operators discover
  # accidental drift via the API rather than having to tail container logs.
  if _SECRET_KEY_CHANGED_FLAG.exists():
    try:
      timestamp = _SECRET_KEY_CHANGED_FLAG.read_text().strip()
    except OSError:
      timestamp = "unknown"
    result["secret_key_changed"] = timestamp

  settings = get_settings()
  # Phase 4 upgrade-available notice: set when the baked image SHA changed
  # from the recorded one. Cleared when they match again.
  _upgrade_flag = Path(settings.data_dir) / ".platform-upgrade-available"
  if _upgrade_flag.exists():
    try:
      result["platform_upgrade_available"] = _upgrade_flag.read_text().strip()
    except OSError:
      result["platform_upgrade_available"] = True

  # F1 non-destructive migration notice: set when first clone-model boot found
  # an existing /data/platform (old overlay shape) and moved it aside to a
  # timestamped .pre-clone quarantine instead of deleting it. Surfaces the
  # quarantine path so the owner can migrate the preserved edits. Absent-when-
  # false, like the flags above, so the golden_debug_status test is unaffected.
  _pre_clone_flag = Path(settings.data_dir) / ".platform-pre-clone-active"
  if _pre_clone_flag.exists():
    try:
      result["platform_pre_clone_active"] = _pre_clone_flag.read_text().strip()
    except OSError:
      result["platform_pre_clone_active"] = True

  return result


@router.get("/capacity")
def debug_capacity(
  _owner: models.Owner = Depends(get_current_owner),
  refresh: bool = Query(default=False),
):
  """Operator capacity view: per-domain attribution + forecast + alert tier.

  During the 2026-09-01 incident an operator had no line-item view of WHICH
  domain filled /data (the culprit — an inactive Codex telemetry DB under
  cli-auth — was structurally un-attributable through the file-explorer du,
  which deny-lists cli-auth). This is that view: mount headroom for host / and
  /data, size-only per-domain attribution (cli-auth by byte totals only), the
  8/5/2 GiB alert tier, and the time-to-exhaustion forecast.

  Mount facts and the forecast come from the snapshot cached by the periodic
  monitor. The per-domain sizes are measured here, on demand: opening the view
  walks the folders unless a measurement a few minutes old exists, and
  ``domains_status`` says which happened. ``refresh=1`` always walks.
  """
  from app.capacity import capacity_snapshot, latest_snapshot
  from app.capacity_attribution import VIEW_MAX_AGE_SECONDS, measure_domains
  from app.capacity_history import forecast, load_samples

  data_dir = get_settings().data_dir
  snapshot = None if refresh else latest_snapshot()
  if snapshot is None:
    # Fresh boot (the monitor has not run yet) or an explicit refresh.
    snapshot = capacity_snapshot(data_dir)
    snapshot["forecast"] = forecast(load_samples(data_dir, limit=1000))
  return {
    **snapshot,
    **measure_domains(
      data_dir, tier=snapshot["alert_tier"],
      max_age_seconds=VIEW_MAX_AGE_SECONDS, force=refresh,
    ),
  }


@router.get("/memory")
def debug_memory(
  _owner: models.Owner = Depends(get_current_owner),
  deep: bool = Query(default=False),
  allocation_limit: int = Query(default=25, ge=0, le=100),
  process_limit: int = Query(default=20, ge=0, le=100),
):
  """Return an explicit memory investigation report.

  Ordinary status reads stay cheap. This endpoint additionally walks cgroup
  processes and, when requested, GC-tracked object types. If opt-in
  tracemalloc was enabled before process import, ``allocation_limit`` source
  locations are included; otherwise its report explains that tracing is off.
  ``retained`` sizes the known long-lived in-process caches and counts loaded
  modules, to be read at two moments of one process's life and compared.
  """
  from app.oom_diagnostics import recent_oom_events

  return {
    **memory_status(include_checkpoints=True),
    "memory_maps": memory_map_summary(),
    "processes": process_inventory(limit=process_limit),
    "runtime_memory": _runtime_memory_ownership(),
    "gc": gc_diagnostics(deep=deep),
    "retained": cache_inventory(),
    "allocations": allocation_report(limit=allocation_limit),
    "oom_events": recent_oom_events(get_settings().data_dir, limit=10),
  }


@router.get("/profile")
def debug_profile(
  _owner: models.Owner = Depends(get_current_owner),
  seconds: float = Query(default=10, ge=1, le=60),
):
  """Sample every backend thread for ``seconds`` and rank busy hot spots.

  Stands in for py-spy, which the container's missing ptrace capability
  blocks. Occupies one worker thread for the window; 409 while another
  profile runs.
  """
  try:
    return sample_thread_stacks(seconds)
  except ProfileInProgress as exc:
    raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/logs")
def debug_logs(
  _owner: models.Owner = Depends(get_current_owner),
  lines: int = Query(default=100, ge=1, le=5000),
  chat_id: str | None = Query(default=None),
):
  """Returns the last N lines from the chat log, optionally filtered by
  chat_id.  Reads from the end of the file efficiently."""
  settings = get_settings()
  log_path = Path(settings.data_dir) / "logs" / "chat.log"
  if not log_path.exists():
    return {"lines": [], "total_size": 0}

  total_size = log_path.stat().st_size

  # Read the last chunk of the file (generous buffer to get enough lines).
  buf_size = min(total_size, lines * 500)
  with open(log_path, "rb") as f:
    f.seek(max(0, total_size - buf_size))
    tail = f.read().decode("utf-8", errors="replace")

  all_lines = tail.strip().split("\n")

  if chat_id:
    all_lines = [l for l in all_lines if chat_id in l]

  # Bound each entry independently so one serialized payload cannot dominate
  # an otherwise line-bounded diagnostic response.
  result = [elide(line, 4000)[0] for line in all_lines[-lines:]]
  return {"lines": result, "total_size": total_size}


# A browser-side opening can outlast any server request: the shell code may
# still be downloading after a rebuild, the main thread may be busy, or the
# chat request may wait behind others. The shell reports openings slower than
# two seconds (frontend/src/lib/chatOpenTiming.js) so the chat log, which
# already carries the server's own slow requests, also says where those went.
TimingMs = Annotated[int, Field(ge=0, le=3_600_000)]
Kilobytes = Annotated[int, Field(ge=0, le=10_000_000)]


class SlowChatRequest(BaseModel):
  sent_ms: TimingMs
  wait_ms: TimingMs
  download_ms: TimingMs
  kb: Kilobytes


class SlowChatOpen(BaseModel):
  chat_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
  opened_by: Literal["navigation", "page load", "pane"]
  shown_ms: TimingMs
  view_started_ms: TimingMs | None = None
  from_saved_copy: bool = False
  chat_request: SlowChatRequest | None = None
  code_files: int = Field(default=0, ge=0, le=100_000)
  code_kb: Kilobytes = 0
  code_done_ms: TimingMs | None = None
  busy_ms: TimingMs | None = None
  page_ready_ms: TimingMs | None = None


def describe_slow_chat_open(
  report: SlowChatOpen, *, agent_chat: str | None = None,
) -> str:
  """One chat-log line naming each part of a slow opening.

  ``agent_chat`` names the chat whose agent drove the browser (a screenshot or
  browser test signs in with that agent's bearer). Those openings say nothing
  about the owner's own devices, so the line says whose browser it was.
  """
  where = f" in agent test browser (chat {agent_chat})" if agent_chat else ""
  parts = [
    f"Slow chat open: chat_id={report.chat_id} shown after {report.shown_ms}ms,"
    f" opened by {report.opened_by}{where}",
  ]
  if report.page_ready_ms is not None:
    parts.append(f"page ready at {report.page_ready_ms}ms")
  if report.view_started_ms is not None:
    parts.append(f"chat view started at {report.view_started_ms}ms")
  request = report.chat_request
  if request is None:
    parts.append("no chat request")
  else:
    parts.append(
      f"chat request sent at {request.sent_ms}ms, answered after"
      f" {request.wait_ms}ms, downloaded in {request.download_ms}ms"
      f" ({request.kb} KB)"
    )
  if report.code_files:
    files = "file" if report.code_files == 1 else "files"
    parts.append(
      f"{report.code_files} code {files} downloaded ({report.code_kb} KB"
      + (f", done at {report.code_done_ms}ms)" if report.code_done_ms is not None else ")")
    )
  else:
    parts.append("no code downloaded")
  parts.append(
    "browser busy unknown" if report.busy_ms is None
    else f"browser busy {report.busy_ms}ms"
  )
  parts.append("shown from saved copy" if report.from_saved_copy else "shown from server")
  return "; ".join(parts)


@router.post(
  "/slow-chat-open", status_code=204, dependencies=[Depends(reject_cross_site)],
)
def record_slow_chat_open(
  report: SlowChatOpen,
  principal: Principal = Depends(get_owner_principal),
) -> None:
  """Write one slow browser-side chat opening to the chat log."""
  _log.warning(describe_slow_chat_open(report, agent_chat=principal.chat_id))


@router.get("/sleep-status")
async def debug_sleep_status(
  _owner: models.Owner = Depends(get_current_owner),
):
  """Could this instance have slept right now, and what falls due next?

  A read-only observation; nothing here sleeps, stops or skips anything.
  ``could_sleep`` is true when nothing is busy, no client or Connect connection
  is open, the instance has been idle for 30 minutes and nothing falls due
  within 10; ``reasons`` says what blocks it otherwise.
  ``could_sleep_ignoring_schedules`` applies the same rule with scheduled app
  jobs set aside; owner-written cron still counts. ``next_due`` is the soonest
  chat wait, park, automatic update
  or cron fire. Browser tabs: the shell reports which apps it shows, not
  whether its page is visible, so ``shell.visibility`` is ``unknown`` and every
  open stream counts. This read records nothing; ``/sleep-history`` is fed by
  the wedged-run sweep's existing once-a-minute tick, which writes a line only
  when a verdict changes. One reading runs at a time on the meter's own worker; while an
  earlier one is stuck this answers 503 instead of queueing behind it.
  """
  try:
    return await sleep_meter.current_status()
  except sleep_meter.LookUnavailable as exc:
    raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/sleep-history")
async def debug_sleep_history(
  _owner: models.Owner = Depends(get_current_owner),
  days: int = Query(default=14, ge=1, le=60),
  tz: str | None = Query(default=None, max_length=64),
):
  """Minutes per local day the instance could have slept, from the recorded
  transitions (``/data/logs/sleep-transitions.jsonl``), with the longest
  stretches. ``tz`` is an IANA zone name; the default is the server's zone. Like
  the status read, it answers 503 while an earlier read is stuck."""
  try:
    return await sleep_meter.history(days, tz)
  except ValueError as exc:
    raise HTTPException(status_code=422, detail=str(exc)) from exc
  except sleep_meter.LookUnavailable as exc:
    raise HTTPException(status_code=503, detail=str(exc)) from exc
