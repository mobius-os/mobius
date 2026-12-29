"""Owner-scheduled automatic platform updates.

At the owner's chosen time this runs the same reviewed steps Settings offers
by hand: check, review the exact release, then apply it while keeping local
changes, let an update agent merge overlaps on a frozen copy (or stop), and
restart once no chat is working. Nothing here merges, tests or restarts in a
new way; every step calls the owning function in ``platform_update``,
``deployment_control`` or ``restart_util``.

This module owns the saved record and the Settings view of it;
``platform_auto_runner`` runs the update. One JSON record holds the schedule, the last scheduled time handled, the
last run's outcome, the run that left the owner a step (``owner_step``), and
the step a run is still waiting on (``pending``).
The handled time is saved before a run starts, so a crash or restart never
repeats a scheduled run.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import threading
from typing import Literal, NamedTuple, TypedDict

from pydantic import ValidationError

from app.broadcast import get_system_broadcast
from app.platform_auto_schedule import AutoUpdateSchedule, latest_slot, next_slot
from app.storage_io import atomic_write

log = logging.getLogger("mobius.platform.auto_update")

STATE_PATH = Path("/data/.platform-auto-update.json")


class OutcomeText(NamedTuple):
  """How one run outcome reads: the dot's tone and the "Last run" sentence in
  Settings, and the notification title (None: no notification)."""

  tone: Literal["", "ok", "warn"]
  text: str
  title: str | None


# The one place that words each outcome; Settings and notifications both read it.
OUTCOMES: dict[str, OutcomeText] = {
  "no_update": OutcomeText("", "No update was available.", None),
  "updated": OutcomeText("ok", "Updated. Your local changes are kept.", "Möbius updated"),
  "agent_fixing": OutcomeText(
    "warn", "The update overlaps your changes. An agent is merging them on a copy.",
    "An agent is finishing the update",
  ),
  "stopped_overlap": OutcomeText(
    "warn", "Stopped: the update overlaps your changes. Nothing changed.", "Update waiting for you",
  ),
  "checks_failed": OutcomeText(
    "warn", "Stopped: the update did not pass its checks. Nothing changed.", "Update not applied",
  ),
  "needs_help": OutcomeText(
    "warn", "Stopped: the update needs help. Open Settings to see what it needs.", "Update needs help",
  ),
  "unconfirmed": OutcomeText(
    "warn", "Not confirmed: the update's status could not be read. Open Settings to check it.",
    "Update not confirmed",
  ),
  "needs_review": OutcomeText(
    "warn", "Waiting for your review: it needs a new container. Choose Review update.",
    "Update waiting for your review",
  ),
  "container_ready": OutcomeText(
    "warn", "Ready: it needs a new container. Choose Finish update.", "Update ready to finish",
  ),
  "restart_postponed": OutcomeText(
    "warn", "Ready. Chats were busy, so the restart waits for the next run.",
    "Update waiting for a restart",
  ),
  "skipped_unfinished": OutcomeText(
    "warn", "Skipped: another update is not finished yet.", "Automatic update skipped",
  ),
  "turned_off": OutcomeText("", "Turned off while waiting. The update waits for you in Settings.", None),
  "failed": OutcomeText("warn", "Failed. Nothing changed.", "Automatic update failed"),
}

# Outcomes where the run stopped on a release and left the update to the owner.
# Settings' own controls (Finish update, Review update) or an update agent can
# still finish it, so the runner watches for that release being installed (an
# unconfirmed run may simply have finished unseen). A skipped run names no
# release, so it has nothing to watch for.
WAITS_FOR_OWNER = frozenset({
  "stopped_overlap", "checks_failed", "needs_help", "unconfirmed", "needs_review",
  "container_ready", "restart_postponed", "turned_off",
})

# Outcomes that leave the owner a step to take, which Settings marks with a
# dot. A merge the owner cancelled is their own choice and asks for nothing.
NEEDS_OWNER = WAITS_FOR_OWNER - {"stopped_overlap"}

# A run that ends like this never reached the update, so what an earlier run
# left the owner (and a restart it owes) still stands.
KEEPS_OWNER_STEP = frozenset({"failed", "skipped_unfinished"})

PENDING_TEXT = {
  "restart": "Ready. Restarts when no chat is working.",
  "restarting": "Restarting to finish the update.",
  "agent": "An agent is merging your changes into the update.",
  "container": "Replacing the container.",
}


class RunRecord(TypedDict):
  at: str
  outcome: str  # a key of OUTCOMES
  target_sha: str | None
  chat_id: str | None
  detail: str | None


class PendingStep(TypedDict):
  """What a run still waits on: quiet for its restart, the restart itself
  (confirmed after boot), an agent's merge, or a container replacement."""

  stage: Literal["restart", "restarting", "agent", "container"]
  target_sha: str | None
  since: str
  chat_id: str | None


class AutoUpdateView(TypedDict):
  schedule: dict
  next_run: str | None
  # Each carries its Settings wording ("tone", "text") from OUTCOMES.
  last_run: dict | None
  pending: dict | None
  # A run left the owner a step and no step of a run is under way:
  # the sidebar's Settings row and the Automatic updates row show a dot.
  needs_owner: bool


# ── record ────────────────────────────────────────────────────────────────

def now() -> datetime:
  return datetime.now(UTC)


def iso(moment: datetime | None) -> str | None:
  return moment.isoformat() if moment else None


def parse_time(value: object) -> datetime | None:
  if not isinstance(value, str):
    return None
  try:
    return datetime.fromisoformat(value)
  except ValueError:
    return None


def read_state(path: Path | None = None) -> dict:
  """The saved record; an unreadable or invalid file reads as turned off."""
  try:
    raw = json.loads((path or STATE_PATH).read_text())
  except (OSError, ValueError):
    return {"schedule": AutoUpdateSchedule()}
  if not isinstance(raw, dict):
    return {"schedule": AutoUpdateSchedule()}
  try:
    schedule = AutoUpdateSchedule.model_validate(raw.get("schedule") or {})
  except ValidationError:
    log.warning("automatic update schedule is invalid; treating it as off")
    schedule = AutoUpdateSchedule()
  return {**raw, "schedule": schedule}


def write_state(state: dict, path: Path | None = None) -> None:
  record = {**state, "schedule": state["schedule"].model_dump(mode="json")}
  atomic_write(path or STATE_PATH, json.dumps(record, indent=2), mode=0o600)


# One lock serialises every read-modify-write of the record: the owner's save
# through the route, and the runner's own writes. A scheduled run can take
# minutes, so the runner never holds it across a run; instead each writer
# re-reads under the lock and changes only the fields it owns, so a schedule
# the owner saves mid-run is kept rather than clobbered by the run's own write.
_LOCK = threading.Lock()


def update_state(mutate, path: Path | None = None) -> dict:
  """Read-modify-write the record under the shared lock. ``mutate`` receives
  the freshly read state and changes only the fields it owns."""
  with _LOCK:
    state = read_state(path)
    before = copy.deepcopy(state)
    mutate(state)
    write_state(state, path)
  if state != before:
    # Open shells re-read the view; many changes send no notification.
    get_system_broadcast().publish({"type": "platform_auto_update_changed"})
  return state


def automatic_run_awaits_agent(target_sha: str | None, path: Path | None = None) -> bool:
  """Whether a scheduled run waits for an update agent to prepare this exact
  release. That run, not the agent, then finishes it by the owner's choices
  (restart when no chat is working, container replacement or Finish update)."""
  pending = read_state(path).get("pending")
  return bool(
    target_sha and pending and pending["stage"] == "agent"
    and pending["target_sha"] == target_sha
  )


def save_schedule(schedule: AutoUpdateSchedule, path: Path | None = None) -> dict:
  """Save the owner's choices. Times already past count as handled, so saving
  at 09:00 a schedule for 03:00 waits for the next 03:00 instead of starting now."""
  def mutate(state: dict) -> None:
    state["schedule"] = schedule
    state["last_handled"] = iso(latest_slot(schedule, now()))
  return update_state(mutate, path)


def claim_slot(slot: datetime, snapshot: dict, path: Path | None = None) -> bool:
  """Claim the due time only if the schedule and run record are still current."""
  with _LOCK:
    state = read_state(path)
    if state != snapshot:
      return False
    state["last_handled"] = iso(slot)
    write_state(state, path)
    return True


def record_run(state: dict, outcome: str, *, target_sha=None, chat_id=None, detail=None) -> RunRecord:
  run = RunRecord(
    at=iso(now()), outcome=outcome, target_sha=target_sha,
    chat_id=chat_id, detail=detail,
  )
  if outcome in NEEDS_OWNER:
    state["owner_step"] = run
  else:
    state["owner_step"] = owner_step(state) if outcome in KEEPS_OWNER_STEP else None
  state["last_run"] = run
  return run


def owner_step(state: dict) -> RunRecord | None:
  """The run whose step is still the owner's to take, kept apart from
  ``last_run`` so a later failed check does not dismiss it. A record saved
  without it reads it from ``last_run``."""
  last = state.get("last_run")
  fallback = last if last and last["outcome"] in NEEDS_OWNER else None
  return state.get("owner_step", fallback)


def drop_cancelled_update(target_sha: str, path: Path | None = None) -> None:
  """The owner cancelled that release's update: neither a step left to them nor
  one a run still waits on is left for it. Another release's stays."""
  def mutate(state: dict) -> None:
    step = owner_step(state)
    if step and step["target_sha"] == target_sha:
      state["owner_step"] = None
    if (state.get("unconfirmed") or {}).get("target_sha") == target_sha:
      state["unconfirmed"] = None
    pending = state.get("pending")
    if not pending or pending["target_sha"] != target_sha:
      return
    state["pending"] = None
    last = state.get("last_run")
    # "An agent is merging them" would otherwise stay as the Last run line.
    if last and last["outcome"] == "agent_fixing" and last["target_sha"] == target_sha:
      record_run(state, "stopped_overlap", target_sha=target_sha, chat_id=last["chat_id"])
  update_state(mutate, path)


def pending_step(stage: str, target_sha: str | None, chat_id: str | None = None) -> PendingStep:
  return PendingStep(stage=stage, target_sha=target_sha, since=iso(now()), chat_id=chat_id)


# ── Settings view ─────────────────────────────────────────────────────────

def _with_text(run: RunRecord | None) -> dict | None:
  if not run:
    return None
  words = OUTCOMES.get(run["outcome"], OUTCOMES["failed"])
  return {**run, "tone": words.tone, "text": words.text}


def _pending_with_text(pending: PendingStep | None) -> dict | None:
  return {**pending, "text": PENDING_TEXT.get(pending["stage"], "")} if pending else None


def view(path: Path | None = None) -> AutoUpdateView:
  state = read_state(path)
  schedule: AutoUpdateSchedule = state["schedule"]
  last_run, pending = state.get("last_run"), state.get("pending")
  return AutoUpdateView(
    schedule=schedule.model_dump(mode="json"),
    next_run=iso(next_slot(schedule, now())),
    last_run=_with_text(last_run),
    pending=_pending_with_text(pending),
    needs_owner=bool(owner_step(state)) and not pending,
  )
