"""Runs the owner's scheduled platform update, one step at a time.

``tick`` is called every minute. When a scheduled time is due it runs one
update through the same reviewed path as Settings (``run_update``). A step
that must wait (quiet for a restart, the restart itself, an update agent's
merge, a container replacement) is saved as ``pending`` and advanced on later
ticks, so the run survives the restart it performs. The owner hears about
every outcome except "no update", through one notification per run.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging

from app import (
  auth, deployment_control, models, platform_activation, platform_update, push,
  restart_util,
)
from app.platform_auto_schedule import AutoUpdateSchedule, due_slot
from app.platform_auto_update import (
  Outcome, PendingStep, iso, now, parse_time, pending_step, read_state,
  record_run, write_state,
)
from app.run_state import running_chat_ids

log = logging.getLogger("mobius.platform.auto_update")

TICK_SECONDS = 60
# With "when no chat is working", a prepared update waits this long for quiet.
QUIET_RESTART_WAIT = timedelta(hours=2)
# A container replacement or agent merge that has not settled by then is
# reported instead of being watched forever.
PENDING_LIMIT = timedelta(hours=24)

_NOTICES: dict[str, tuple[str, str]] = {
  "updated": ("Möbius updated", "The automatic update finished. Your local changes are kept."),
  "agent_fixing": (
    "An agent is finishing the update",
    "The update overlaps your local changes. An agent is merging them on a copy; "
    "your Möbius is unchanged until it finishes.",
  ),
  "stopped_overlap": (
    "Update waiting for you",
    "The update overlaps your local changes. Nothing changed. Open Settings to "
    "finish it with an agent.",
  ),
  "checks_failed": (
    "Update not applied",
    "The update did not pass its checks with your local changes. Nothing changed.",
  ),
  "needs_help": ("Update needs help", "Open Settings to see what the update needs."),
  "container_ready": (
    "Update ready to finish",
    "It needs a new container. Open Settings and choose Finish update.",
  ),
  "restart_postponed": (
    "Update waiting for a restart",
    "Chats were busy for 2 hours. Möbius tries again at the next scheduled time, "
    "or restart from Settings.",
  ),
  "skipped_unfinished": (
    "Automatic update skipped",
    "Another update is not finished yet. Open Settings to finish it.",
  ),
  "failed": ("Automatic update failed", "Nothing changed. Open Settings to check for updates."),
}

_restart_task: asyncio.Task | None = None
# A restart this run started is judged only by a later process: until the
# drain ends this one, the update is still owed by design.
_PROCESS_STARTED = now()


class RunResult:
  """One run's outcome, and the step it still waits on, if any."""

  def __init__(self, outcome: Outcome | None, *, target_sha=None, chat_id=None,
               detail=None, pending=None) -> None:
    self.outcome = outcome
    self.target_sha = target_sha
    self.chat_id = chat_id
    self.detail = detail
    self.pending = pending


# ── the minute tick ───────────────────────────────────────────────────────

async def tick(session_factory) -> None:
  state = await asyncio.to_thread(read_state)
  if state.get("pending"):
    result = await advance_pending(session_factory, state)
  else:
    slot = due_slot(state["schedule"], now(), parse_time(state.get("last_handled")))
    if slot is None:
      return
    state["last_handled"] = iso(slot)
    await asyncio.to_thread(write_state, state)
    result = await run_update(session_factory, state["schedule"])
  await _settle(session_factory, state, result)


async def _settle(session_factory, state: dict, result: RunResult) -> None:
  # Later ticks keep watching a started restart; only the move into it starts one.
  was_restarting = (state.get("pending") or {}).get("stage") == "restarting"
  state["pending"] = result.pending
  if result.outcome is not None:
    record_run(state, result.outcome, target_sha=result.target_sha,
               chat_id=result.chat_id, detail=result.detail)
  await asyncio.to_thread(write_state, state)
  if result.outcome in _NOTICES:
    await _notify(session_factory, state["last_run"])
  if result.pending and result.pending["stage"] == "restarting" and not was_restarting:
    _start_restart()


async def _notify(session_factory, run: dict) -> None:
  title, body = _NOTICES[run["outcome"]]
  if run["outcome"] == "failed" and run.get("detail"):
    body = f"{body} ({run['detail']})"
  chat_id = run.get("chat_id")
  with session_factory() as db:
    owner = db.query(models.Owner.id).first()
    if owner is None:
      return
    await push.notify_owner_async(
      db, owner[0], title=title, body=body, source_type="platform_auto_update",
      notification_id=f"platform-auto-update-{run['at']}",
      target=f"/shell/?chat={chat_id}" if chat_id else "/shell/?settings",
    )


def _start_restart() -> None:
  """Restart outside the supervisor task: the drain stops supervisors, and it
  must not cancel the restart it is part of."""
  global _restart_task
  _restart_task = asyncio.create_task(
    restart_util.restart_this_worker(), name="mobius:platform-auto-update-restart",
  )


# ── one scheduled run ─────────────────────────────────────────────────────

async def _release_target() -> tuple[str | None, str | None]:
  if platform_activation.deployment_kind() != "railway":
    return None, None
  release = await deployment_control.latest_official_release()
  return release["build_sha"], release["image_digest"]


def _plan(preview: dict) -> dict:
  return {key: preview[key] for key in ("plan_id", "current_sha", "target_sha", "image_digest")}


async def run_update(session_factory, schedule: AutoUpdateSchedule) -> RunResult:
  """Check for an update and take it as far as the owner's choices allow."""
  try:
    return await _run_update(session_factory, schedule)
  except (platform_update.PlatformUpdateError, deployment_control.DeploymentControlError) as exc:
    log.warning("automatic update stopped: %s", exc)
    return RunResult("failed", detail=str(exc))
  except Exception as exc:
    log.error("automatic update failed: %r", exc, exc_info=True)
    return RunResult("failed")


async def _run_update(session_factory, schedule: AutoUpdateSchedule) -> RunResult:
  target, digest = await _release_target()
  status = await asyncio.to_thread(platform_update.check_for_updates, target_sha=target)
  if status["unfinished_update"] or status["state"] == "conflict":
    return RunResult("skipped_unfinished")
  preview = await asyncio.to_thread(
    platform_update.platform_update_preview, target_sha=target, image_digest=digest,
  )
  if not preview["available"]:
    # An update prepared earlier may still owe its restart.
    if status["needs_restart"]:
      return RunResult(None, pending=pending_step("restart", status["checked_target_sha"]))
    return RunResult("no_update")
  plan = _plan(preview)
  if preview["conflict_paths"]:
    return await _hand_overlap(session_factory, schedule, plan, park=True)
  activation = preview["activation"]
  if platform_activation.requires_agent_activation(activation):
    return RunResult("needs_help", target_sha=plan["target_sha"])
  if "image_rebuild" in activation["required_actions"]:
    return await _hand_container(session_factory, schedule, plan)
  with session_factory() as db:
    result = await platform_update.apply_platform_update(db, **plan)
  return await _after_apply(session_factory, schedule, plan, result)


async def _after_apply(session_factory, schedule, plan: dict, result: dict) -> RunResult:
  target = plan["target_sha"]
  match result["state"]:
    case "restart_needed":
      return RunResult(None, pending=pending_step("restart", target))
    case "up_to_date":
      return RunResult("updated", target_sha=target)
    case "conflict":
      return await _hand_overlap(session_factory, schedule, plan, park=False)
    case "rolled_back":
      return RunResult("checks_failed", target_sha=target, detail=result.get("error"))
    case _:
      return RunResult("needs_help", target_sha=target)


async def _hand_overlap(session_factory, schedule, plan: dict, *, park: bool) -> RunResult:
  """Overlapping local changes: an update agent merges them on a frozen copy,
  exactly as Fix with an agent does, or the run stops for the owner."""
  target = plan["target_sha"]
  if schedule.on_conflict == "stop":
    return RunResult("stopped_overlap", target_sha=target)
  if park:
    await asyncio.to_thread(platform_update.park_update_for_agent, **plan)
  with session_factory() as db:
    chat = await platform_update.create_platform_conflict_resolver_chat(db, agent=schedule.agent)
  chat_id = chat["chat_id"]
  return RunResult("agent_fixing", target_sha=target, chat_id=chat_id,
                   pending=pending_step("agent", target, chat_id))


async def _hand_container(session_factory, schedule, plan: dict) -> RunResult:
  """A new container is needed. By default the owner presses Finish update."""
  target = plan["target_sha"]
  if schedule.container == "ask":
    return RunResult("container_ready", target_sha=target)
  with session_factory() as db:
    owner = db.query(models.Owner).first()
    # The Host controller drains with this token; refresh it as the route does.
    await asyncio.to_thread(auth.write_service_token, owner.username, owner.token_epoch)
    result = await deployment_control.request_reviewed_rebuild(db=db, **plan)
  if result.get("state") in ("conflict", "rolled_back"):
    return await _after_apply(session_factory, schedule, plan, result)
  return RunResult(None, pending=pending_step("container", target))


# ── steps that wait ───────────────────────────────────────────────────────

async def advance_pending(session_factory, state: dict) -> RunResult:
  pending = state["pending"]
  try:
    status = await asyncio.to_thread(platform_update.platform_status)
  except Exception as exc:
    log.warning("automatic update could not read status: %r", exc)
    return RunResult(None, pending=pending)
  stage = pending["stage"]
  if stage == "restart":
    return await _await_quiet(session_factory, state["schedule"], pending, status)
  if stage == "agent":
    return _await_agent(pending, status)
  return _await_boot(pending, status)


def _update_is_live(status: dict) -> bool:
  return not status["needs_restart"] and status["unfinished_update"] is None


async def _await_quiet(session_factory, schedule, pending: PendingStep, status: dict) -> RunResult:
  target = pending["target_sha"]
  if _update_is_live(status):
    return RunResult("updated", target_sha=target)
  with session_factory() as db:
    busy = bool(running_chat_ids(db))
  waited = now() - parse_time(pending["since"])
  if schedule.restart == "when_idle" and busy:
    if waited > QUIET_RESTART_WAIT:
      return RunResult("restart_postponed", target_sha=target)
    return RunResult(None, pending=pending)
  try:
    await asyncio.to_thread(restart_util.validate_restart_source)
  except restart_util.RestartSourceInvalid as exc:
    return RunResult("needs_help", target_sha=target, detail=str(exc))
  return RunResult(None, pending={**pending_step("restarting", target), "chat_id": pending["chat_id"]})


def _await_agent(pending: PendingStep, status: dict) -> RunResult:
  """The agent prepares the update; this run then restarts it when quiet."""
  unfinished = status["unfinished_update"]
  if unfinished and unfinished["stage"] == "finish":
    if unfinished["action"] == "replace":
      return RunResult("container_ready", target_sha=pending["target_sha"], chat_id=pending["chat_id"])
    return RunResult(None, pending={**pending_step("restart", pending["target_sha"]), "chat_id": pending["chat_id"]})
  if unfinished or status["state"] == "conflict":
    return _until_limit(pending)
  if status["needs_restart"]:
    return RunResult(None, pending={**pending_step("restart", pending["target_sha"]), "chat_id": pending["chat_id"]})
  # Swapped in by the agent's own restart, or cancelled from Settings.
  outcome = "updated" if status["state"] != "available" else "stopped_overlap"
  return RunResult(outcome, target_sha=pending["target_sha"], chat_id=pending["chat_id"])


def _await_boot(pending: PendingStep, status: dict) -> RunResult:
  """After the restart or container replacement this run started."""
  if pending["stage"] == "restarting" and parse_time(pending["since"]) >= _PROCESS_STARTED:
    return _until_limit(pending)
  if _update_is_live(status):
    return RunResult("updated", target_sha=pending["target_sha"], chat_id=pending["chat_id"])
  if pending["stage"] == "restarting":
    return RunResult("needs_help", target_sha=pending["target_sha"], chat_id=pending["chat_id"])
  return _until_limit(pending)


def _until_limit(pending: PendingStep) -> RunResult:
  if now() - parse_time(pending["since"]) > PENDING_LIMIT:
    return RunResult("needs_help", target_sha=pending["target_sha"], chat_id=pending["chat_id"])
  return RunResult(None, pending=pending)


async def run_forever(session_factory) -> None:
  while True:
    await asyncio.sleep(TICK_SECONDS)
    try:
      await tick(session_factory)
    except asyncio.CancelledError:
      raise
    except Exception as exc:
      log.error("automatic update tick failed: %s", exc, exc_info=True)
