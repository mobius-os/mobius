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
from dataclasses import dataclass
from datetime import timedelta
import logging
import subprocess

from app import (
  auth, deployment_control, models, platform_activation, platform_update, push,
  restart_util,
)
from app.platform_auto_schedule import AutoUpdateSchedule, due_slot
from app.platform_auto_update import (
  KEEPS_OWNER_STEP, OUTCOMES, WAITS_FOR_OWNER, PendingStep, claim_slot, now,
  owner_step, parse_time, pending_step, read_state, record_run, update_state,
)
from app.run_state import running_chat_ids

log = logging.getLogger("mobius.platform.auto_update")

TICK_SECONDS = 60
# With "when no chat is working", a prepared update waits this long for quiet.
QUIET_RESTART_WAIT = timedelta(hours=2)
# A container replacement or agent merge that has not settled by then is
# reported instead of being watched forever.
PENDING_LIMIT = timedelta(hours=24)

_restart_task: asyncio.Task | None = None
# A restart this run started is judged only by a later process: until the
# drain ends this one, the update is still owed by design.
_PROCESS_STARTED = now()


@dataclass(frozen=True)
class RunResult:
  """One run's outcome (a key of OUTCOMES), and the step it still waits on."""

  outcome: str | None
  target_sha: str | None = None
  chat_id: str | None = None
  detail: str | None = None
  pending: PendingStep | None = None
  # The waiting step given up on because its status stayed unreadable past
  # PENDING_LIMIT: it still decides the off switch and any restart owed.
  unread: PendingStep | None = None


# ── the minute tick ───────────────────────────────────────────────────────

async def tick(session_factory) -> None:
  state = await asyncio.to_thread(read_state)
  pending = state.get("pending")
  if pending and not state["schedule"].enabled and pending["stage"] in ("restart", "agent"):
    # Turning the schedule off hands a waiting update back to the owner:
    # Settings' own Restart and Finish controls take over from here.
    result = RunResult("turned_off", pending["target_sha"], pending["chat_id"])
  elif pending:
    result = await advance_pending(session_factory, state)
  else:
    # A finished update is reported before a due run can overwrite its line.
    # The due time is then judged from, and claimed against, the same record,
    # so a schedule the owner saves during the catch-up's read is honored.
    state = await _catch_up_finished(session_factory, state) or state
    slot = due_slot(state["schedule"], now(), parse_time(state.get("last_handled")))
    if slot is None:
      return
    if not await asyncio.to_thread(claim_slot, slot, state):
      return  # A save or another tick won the race. Re-evaluate next minute.
    result = await run_update(session_factory, state["schedule"], state.get("owed_restart"))
  await _settle(session_factory, state, result)


async def _settle(session_factory, snapshot: dict, result: RunResult) -> None:
  # Later ticks keep watching a started restart; only the move into it starts one.
  was_restarting = (snapshot.get("pending") or {}).get("stage") == "restarting"
  applied: dict = {}

  def commit(state: dict) -> None:
    if was_restarting and state.get("pending") != snapshot["pending"]:
      # Its restart was refused while this tick watched it, and that already
      # settled this attempt (``_settle_refused_restart``).
      applied["result"] = RunResult(None)
      return
    # The run read the record minutes ago; keep whatever the owner saved since
    # (schedule, last_handled) and write back only the fields the run owns.
    if snapshot.get("pending") and state.get("pending") != snapshot["pending"]:
      # The owner cancelled that step while this tick was looking at it.
      applied["result"] = RunResult(None)
      return
    res = result
    waiting = res.pending or res.unread
    if (waiting and not state["schedule"].enabled
        and (waiting["stage"] in ("restart", "agent")
             or (waiting["stage"] == "restarting" and not was_restarting))):
      # The owner turned the schedule off during the run: hand the waiting
      # step back, so Settings' own Restart and Finish controls take over.
      res = RunResult("turned_off", waiting["target_sha"], waiting["chat_id"])
    state["pending"] = res.pending
    step = owner_step(state)
    if res.outcome == "skipped_unfinished" and step and step == state.get("last_run"):
      # The earlier line still names the owner's step. A skip would bury it
      # and send a second notice, so the record stays as that run left it.
      applied["result"] = RunResult(None)
      return
    state["owed_restart"] = _owed_restart(res, state.get("owed_restart"))
    if res.outcome == "unconfirmed":
      # Kept apart from Last run, so a later run that cannot check (failed,
      # no update) does not drop it: once status shows it installed, it is
      # reported as updated. A later run that takes up a release supersedes it.
      state["unconfirmed"] = {"target_sha": res.target_sha, "chat_id": res.chat_id}
    elif res.pending or res.target_sha:
      state["unconfirmed"] = None
    if res.outcome is not None:
      record_run(state, res.outcome, target_sha=res.target_sha,
                 chat_id=res.chat_id, detail=res.detail)
    applied["result"] = res

  state = await asyncio.to_thread(update_state, commit)
  result = applied["result"]
  if result.outcome is not None and OUTCOMES[result.outcome].title:
    await _notify(session_factory, state["last_run"])
  if result.pending and result.pending["stage"] == "restarting" and not was_restarting:
    _start_restart(session_factory, result.pending)


async def _settle_refused_restart(
  session_factory, attempt: PendingStep, refusal: restart_util.RestartSourceInvalid,
) -> None:
  """End exactly the attempt whose restart the last check refused, as the
  check before it does (``_await_quiet``). The update stays ready: the next
  run or Settings' own Restart starts a fresh attempt."""
  settled = False

  def commit(state: dict) -> None:
    nonlocal settled
    if state.get("pending") != attempt:
      return
    state["pending"] = None
    record_run(state, "needs_help", target_sha=attempt["target_sha"],
               chat_id=attempt["chat_id"], detail=str(refusal))
    settled = True

  state = await asyncio.to_thread(update_state, commit)
  if settled:
    await _notify(session_factory, state["last_run"])


def _owed_restart(result: RunResult, owed: str | None) -> str | None:
  """The release whose restart the schedule still owes; the next run that can
  read status retries it if that release is still the installed one. Only a
  restart never started is owed: a started restart or replacement is not."""
  if result.outcome == "restart_postponed":
    return result.target_sha
  if result.unread and result.unread["stage"] == "restart":
    return result.target_sha
  if result.outcome in KEEPS_OWNER_STEP:
    # That run never reached the update, so whatever it owed is still owed.
    return owed
  return None


async def _notify(session_factory, run: dict) -> None:
  words = OUTCOMES[run["outcome"]]
  body = f"{words.text} ({run['detail']})" if run.get("detail") else words.text
  chat_id = run.get("chat_id")
  with session_factory() as db:
    owner = db.query(models.Owner.id).first()
    if owner is None:
      return
    await push.notify_owner_async(
      db, owner[0], title=words.title, body=body, source_type="platform_auto_update",
      notification_id=f"platform-auto-update-{run['at']}",
      target=f"/shell/?chat={chat_id}" if chat_id else "/shell/?settings",
    )


def _start_restart(session_factory, attempt: PendingStep) -> None:
  """Restart outside the supervisor task: the drain stops supervisors, and it
  must not cancel the restart it is part of."""
  global _restart_task

  async def restart() -> None:
    refusal = await restart_util.restart_this_worker()
    if refusal is not None:
      await _settle_refused_restart(session_factory, attempt, refusal)

  _restart_task = asyncio.create_task(
    restart(), name="mobius:platform-auto-update-restart",
  )


# ── one scheduled run ─────────────────────────────────────────────────────

async def _release_target() -> tuple[str | None, str | None]:
  if not platform_update.account_service_names_release():
    return None, None
  release = await deployment_control.latest_official_release()
  return release["build_sha"], release["image_digest"]


def _plan(preview: dict) -> dict:
  return {key: preview[key] for key in ("plan_id", "current_sha", "target_sha", "image_digest")}


async def run_update(
  session_factory, schedule: AutoUpdateSchedule, owed_restart: str | None = None,
) -> RunResult:
  """Check for an update and take it as far as the owner's choices allow."""
  try:
    return await _run_update(session_factory, schedule, owed_restart)
  except (platform_update.PlatformUpdateError, deployment_control.DeploymentControlError) as exc:
    log.warning("automatic update stopped: %s", exc)
    return RunResult("failed", detail=str(exc))
  except Exception as exc:
    log.error("automatic update failed: %r", exc, exc_info=True)
    return RunResult("failed")


async def _run_update(session_factory, schedule: AutoUpdateSchedule, owed_restart: str | None) -> RunResult:
  target, digest = await _release_target()
  status = await asyncio.to_thread(platform_update.check_for_updates, target_sha=target)
  unfinished = status["unfinished_update"]
  if unfinished and unfinished["stage"] == "finish":
    return await _finish_prepared(session_factory, schedule, unfinished)
  if unfinished or status["state"] == "conflict":
    return RunResult("skipped_unfinished")
  # With no release offered there is nothing to review: a review refuses a
  # work branch, which neither an owed restart nor "no update" is affected by.
  if not status["available"]:
    if _owes_restart(status, owed_restart):
      return RunResult(None, pending=pending_step("restart", owed_restart))
    return RunResult("no_update")
  preview = await asyncio.to_thread(
    platform_update.platform_update_preview, target_sha=target, image_digest=digest,
  )
  if not preview["available"]:
    if _owes_restart(status, owed_restart):
      return RunResult(None, pending=pending_step("restart", owed_restart))
    return RunResult("no_update")
  plan = _plan(preview)
  if preview["conflict_paths"]:
    return await _hand_overlap(session_factory, schedule, plan, park=True)
  activation = preview["activation"]
  if platform_activation.requires_agent_activation(activation):
    return RunResult("needs_help", plan["target_sha"])
  if "image_rebuild" in activation["required_actions"]:
    return await _hand_container(session_factory, schedule, plan)
  with session_factory() as db:
    result = await platform_update.apply_platform_update(db, **plan)
  return await _after_apply(session_factory, schedule, plan, result)


def _owes_restart(status: dict, owed_restart: str | None) -> bool:
  """Only a restart this schedule owes for an installed release is retried.
  Other pending work (an agent's committed edits) keeps its own restart card."""
  return bool(
    status["needs_restart"] and owed_restart
    and owed_restart == status["installed_release_sha"]
  )


async def _finish_prepared(
  session_factory, schedule: AutoUpdateSchedule, unfinished: dict, pending: PendingStep | None = None,
) -> RunResult:
  """An update already prepared (by an update agent, or before a postponed
  restart) is finished instead of skipped: its restart when quiet, or its
  container replacement."""
  target = unfinished["target_sha"]
  chat_id = pending["chat_id"] if pending else None
  if unfinished["action"] == "restart":
    return RunResult(None, pending=pending_step("restart", target, chat_id))
  try:
    release, digest = await _release_target()
    preview = await asyncio.to_thread(
      platform_update.platform_update_preview, target_sha=release or target, image_digest=digest,
    )
  except (platform_update.PlatformUpdateError, deployment_control.DeploymentControlError) as exc:
    if pending is None:
      raise  # A fresh run reports the failure through run_update.
    # Retry only these reads, never a rebuild request with an uncertain result.
    log.warning("automatic update could not review the prepared release: %s", exc)
    return _until_limit(pending)
  if preview["target_sha"] != target or "image_rebuild" not in preview["activation"]["required_actions"]:
    return RunResult("container_ready", target, chat_id)
  return await _hand_container(session_factory, schedule, _plan(preview), chat_id)


async def _after_apply(session_factory, schedule, plan: dict, result: dict) -> RunResult:
  target = plan["target_sha"]
  match result["state"]:
    case "restart_needed":
      return RunResult(None, pending=pending_step("restart", target))
    case "up_to_date":
      return RunResult("updated", target)
    case "conflict":
      return await _hand_overlap(session_factory, schedule, plan, park=False)
    case "rolled_back":
      return RunResult("checks_failed", target, detail=result.get("error"))
    case _:
      return RunResult("needs_help", target)


async def _hand_overlap(session_factory, schedule, plan: dict, *, park: bool) -> RunResult:
  """Overlapping local changes: an update agent merges them on a frozen copy,
  exactly as Fix with an agent does, on the background agent."""
  target = plan["target_sha"]
  if park:
    await asyncio.to_thread(platform_update.park_update_for_agent, **plan)
  with session_factory() as db:
    chat = await platform_update.create_platform_conflict_resolver_chat(
      db, agent=None, automatic=True,
    )
  chat_id = chat["chat_id"]
  # Returning a bound chat starts no new turn. Only a fresh chat needs
  # confirmation that its first turn actually started.
  if chat["created"] and not chat["started"]:
    return RunResult("needs_help", target, chat_id)
  return RunResult("agent_fixing", target, chat_id, pending=pending_step("agent", target, chat_id))


async def _hand_container(
  session_factory, schedule, plan: dict, chat_id: str | None = None,
) -> RunResult:
  """A new container is needed: replace it. A server that cannot do that
  leaves the update waiting for the owner's review."""
  target = plan["target_sha"]
  try:
    with session_factory() as db:
      owner = db.query(models.Owner).first()
      # The Host controller drains with this token; refresh it as the route does.
      await asyncio.to_thread(auth.write_service_token, owner.username, owner.token_epoch)
      result = await deployment_control.request_reviewed_rebuild(db=db, **plan)
  except deployment_control.DeploymentControlError as exc:
    # This server cannot replace its own container: the update waits for review.
    return RunResult("needs_review", target, chat_id, detail=exc.message)
  if result.get("state") in ("conflict", "rolled_back"):
    return await _after_apply(session_factory, schedule, plan, result)
  return RunResult(None, pending=pending_step("container", target, chat_id))


async def _catch_up_finished(session_factory, state: dict) -> dict | None:
  """A run that stopped for the owner is often finished another way: Finish
  update, Review update, or an update agent. Once that release is installed,
  Last run says Updated (at the run's own time) instead of asking for a step
  that no longer exists. An update left unconfirmed may have finished by
  itself: that is reported as its own success, now, as a confirmed run would
  be, even after later runs that could not check. Either way the restart owed
  for that release is settled too. Returns the record it wrote, if any."""
  last = state.get("last_run")
  line = last if last and last["outcome"] in WAITS_FOR_OWNER else None
  # A step kept through a later failed check is watched under that newer line.
  waiting = line or owner_step(state)
  unseen = state.get("unconfirmed")
  if not waiting and not unseen:
    return None
  try:
    status = await asyncio.to_thread(platform_update.platform_status)
  except Exception as exc:
    log.warning("automatic update could not read status: %r", exc)
    return None
  unseen_done = bool(unseen) and await asyncio.to_thread(_installed, status, unseen["target_sha"])
  waiting_done = bool(waiting) and await asyncio.to_thread(_installed, status, waiting["target_sha"])
  if not unseen_done and not waiting_done:
    await _stand_down(state, status)
    return None
  # ``needs_restart`` reports only the highest activation level, so a local
  # proxy edit can hide a server restart that is still required.
  restart_required = (
    platform_activation.ActivationLevel.SERVER_RESTART.value
    in status["activation"]["required_actions"]
  )
  confirmed: dict = {}

  def still_owed(fresh: dict, target: str | None) -> bool:
    # A postponed restart for this release stays owed until it is done.
    # Without one, a required restart belongs to later local work.
    return restart_required and fresh.get("owed_restart") == target

  def finished(fresh: dict, target: str | None) -> None:
    if fresh.get("owed_restart") == target:
      fresh["owed_restart"] = None

  def mutate(fresh: dict) -> None:
    if fresh.get("pending"):
      return
    if (unseen_done and fresh.get("unconfirmed") == unseen
        and not still_owed(fresh, unseen["target_sha"])):
      fresh["unconfirmed"] = None
      confirmed["run"] = record_run(
        fresh, "updated", target_sha=unseen["target_sha"], chat_id=unseen["chat_id"],
      )
      finished(fresh, unseen["target_sha"])
    elif (waiting_done and fresh.get("last_run") == last
          and not still_owed(fresh, waiting["target_sha"])):
      finished(fresh, waiting["target_sha"])
      if not line:
        fresh["owner_step"] = None
        return
      record_run(fresh, "updated", target_sha=line["target_sha"], chat_id=line["chat_id"])
      fresh["last_run"]["at"] = line["at"]

  fresh = await asyncio.to_thread(update_state, mutate)
  if confirmed:
    await _notify(session_factory, confirmed["run"])
  return fresh


async def _stand_down(state: dict, status: dict) -> None:
  """With the schedule off no later run looks at the update again, so the
  owner's step is dropped once nothing is half-done: they cancelled or
  declined it, and Settings offers it again by itself."""
  step = owner_step(state)
  if state["schedule"].enabled or not step:
    return
  if await asyncio.to_thread(_half_done, status, step["target_sha"]):
    return

  def mutate(fresh: dict) -> None:
    if owner_step(fresh) == step and not fresh["schedule"].enabled:
      fresh["owner_step"] = None
      if (fresh.get("unconfirmed") or {}).get("target_sha") == step["target_sha"]:
        fresh["unconfirmed"] = None

  await asyncio.to_thread(update_state, mutate)


# ── steps that wait ───────────────────────────────────────────────────────

async def advance_pending(session_factory, state: dict) -> RunResult:
  pending = state["pending"]
  try:
    status = await asyncio.to_thread(platform_update.platform_status)
  except Exception as exc:
    log.warning("automatic update could not read status: %r", exc)
    status = None
  # Every stage needs an absolute start time to enforce its wait or judge a
  # restart. A damaged record must not wedge the tick or start a fresh wait:
  # it dispatches nothing, says Updated only for a confirmed install, and
  # otherwise hands the step back. The install check may ask Git about release
  # ancestry, so it runs in a worker, and a Git failure counts as unconfirmed.
  since = parse_time(pending.get("since"))
  if since is None or since.tzinfo is None:
    target, chat_id = pending["target_sha"], pending["chat_id"]
    installed = False
    if status is not None:
      try:
        installed = await asyncio.to_thread(_installed, status, target)
      except (OSError, subprocess.SubprocessError) as exc:
        log.warning("automatic update could not confirm the install: %r", exc)
    if installed:
      return RunResult("updated", target, chat_id)
    return RunResult("needs_help", target, chat_id)
  if status is None:
    if now() - since > PENDING_LIMIT:
      # Unseen is not failed: the step may well have finished.
      return RunResult("unconfirmed", pending["target_sha"], pending["chat_id"], unread=pending)
    return RunResult(None, pending=pending)
  stage = pending["stage"]
  if stage == "restart":
    return await _await_quiet(session_factory, state["schedule"], pending, status)
  if stage == "agent":
    return await _await_agent(session_factory, state["schedule"], pending, status)
  return await asyncio.to_thread(_await_boot, pending, status)


def _installed(status: dict, target: str | None) -> bool:
  """The run's release is installed, itself or inside a newer one, and nothing
  is owed. Review update offers the latest release, which may be newer than the
  one a run stopped on."""
  return (
    not status["needs_restart"] and status["unfinished_update"] is None
    and platform_update.release_contains(target, status["installed_release_sha"])
  )


def _half_done(status: dict, target: str | None) -> bool:
  """The run's release is parked, prepared, or installed and waiting for its
  restart, itself or inside a newer one. Another release's update does not count."""
  unfinished = status["unfinished_update"]
  if unfinished is None and status["state"] == "conflict":
    return True
  if unfinished and platform_update.release_contains(target, unfinished["target_sha"]):
    return True
  return bool(
    status["needs_restart"]
    and platform_update.release_contains(target, status["installed_release_sha"])
  )


def _ended(pending: PendingStep, status: dict) -> RunResult:
  """The outcome once nothing more is happening for this update."""
  target, chat_id = pending["target_sha"], pending["chat_id"]
  if _installed(status, target):
    return RunResult("updated", target, chat_id)
  if status["state"] == "rolled_back":
    return RunResult("checks_failed", target, chat_id, detail=status.get("rollback_error"))
  return RunResult("needs_help", target, chat_id)


async def _await_quiet(session_factory, schedule, pending: PendingStep, status: dict) -> RunResult:
  target, chat_id = pending["target_sha"], pending["chat_id"]
  unfinished = status["unfinished_update"]
  if unfinished is not None:
    if (unfinished["stage"] != "finish" or unfinished["action"] != "restart"
        or unfinished["target_sha"] != target):
      return RunResult("needs_help", target, chat_id)
  elif not status["needs_restart"] or status["installed_release_sha"] != target:
    return await asyncio.to_thread(_ended, pending, status)
  with session_factory() as db:
    busy = bool(running_chat_ids(db))
  if busy:
    if now() - parse_time(pending["since"]) > QUIET_RESTART_WAIT:
      return RunResult("restart_postponed", target, chat_id)
    return RunResult(None, pending=pending)
  try:
    await asyncio.to_thread(restart_util.wait_for_restart_source)
    await asyncio.to_thread(restart_util.validate_restart_source)
  except restart_util.RestartSourceInvalid as exc:
    return RunResult("needs_help", target, chat_id, detail=str(exc))
  return RunResult(None, pending=pending_step("restarting", target, chat_id))


async def _await_agent(session_factory, schedule, pending: PendingStep, status: dict) -> RunResult:
  """The agent prepares the update; this run then finishes it: a restart when
  quiet, or the container replacement."""
  target, chat_id = pending["target_sha"], pending["chat_id"]
  unfinished = status["unfinished_update"]
  if unfinished and unfinished["stage"] == "finish":
    if unfinished["target_sha"] != target:
      return RunResult("needs_help", target, chat_id)
    return await _finish_prepared(session_factory, schedule, unfinished, pending)
  if unfinished or status["state"] == "conflict":
    return _until_limit(pending)
  if status["needs_restart"] and status["installed_release_sha"] == target:
    return RunResult(None, pending=pending_step("restart", target, chat_id))
  if status["state"] == "available":
    # Cancelled from Settings: the update is offered again.
    return RunResult("stopped_overlap", target, chat_id)
  return await asyncio.to_thread(_ended, pending, status)


def _await_boot(pending: PendingStep, status: dict) -> RunResult:
  """After the restart or container replacement this run started."""
  if pending["stage"] == "restarting" and parse_time(pending["since"]) >= _PROCESS_STARTED:
    return _until_limit(pending)
  if _installed(status, pending["target_sha"]) or pending["stage"] == "restarting":
    return _ended(pending, status)
  return _until_limit(pending)


def _until_limit(pending: PendingStep) -> RunResult:
  if now() - parse_time(pending["since"]) > PENDING_LIMIT:
    return RunResult("needs_help", pending["target_sha"], pending["chat_id"])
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
