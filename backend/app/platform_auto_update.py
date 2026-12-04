"""Owner-scheduled automatic platform updates.

At the owner's chosen time this runs the same reviewed steps Settings offers
by hand: check, review the exact release, then apply it while keeping local
changes, let an update agent merge overlaps on a frozen copy (or stop), and
restart once no chat is working. Nothing here merges, tests or restarts in a
new way; every step calls the owning function in ``platform_update``,
``deployment_control`` or ``restart_util``.

This module owns the saved record and the Settings view of it;
``platform_auto_runner`` runs the update. One JSON record holds the schedule, the last scheduled time handled, the
last run's outcome, and the step a run is still waiting on (``pending``).
The handled time is saved before a run starts, so a crash or restart never
repeats a scheduled run.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import threading
from typing import Literal, NamedTuple, TypedDict
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from app import models
from app.platform_auto_schedule import AutoUpdateSchedule, latest_slot, next_slot
from app.storage_io import atomic_write

log = logging.getLogger("mobius.platform.auto_update")

STATE_PATH = Path("/data/.platform-auto-update.json")
# Settings shows chat activity by hour from this many recent chats.
ACTIVITY_SAMPLE = 500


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
# still finish it, so the runner watches for that release being installed. A
# skipped run names no release, so it has nothing to watch for.
WAITS_FOR_OWNER = frozenset({
  "stopped_overlap", "checks_failed", "needs_help", "needs_review",
  "container_ready", "restart_postponed", "turned_off",
})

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
  activity_by_hour: list[int]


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
    mutate(state)
    write_state(state, path)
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


def claim_slot(slot: datetime, path: Path | None = None) -> None:
  """Mark a scheduled time as handled before its run starts, keeping a schedule
  the owner saves in the same moment."""
  def mutate(state: dict) -> None:
    state["last_handled"] = iso(slot)
  update_state(mutate, path)


def record_run(state: dict, outcome: str, *, target_sha=None, chat_id=None, detail=None) -> RunRecord:
  run = RunRecord(
    at=iso(now()), outcome=outcome, target_sha=target_sha,
    chat_id=chat_id, detail=detail,
  )
  state["last_run"] = run
  return run


def pending_step(stage: str, target_sha: str | None, chat_id: str | None = None) -> PendingStep:
  return PendingStep(stage=stage, target_sha=target_sha, since=iso(now()), chat_id=chat_id)


# ── Settings view ─────────────────────────────────────────────────────────

def chat_activity_by_hour(db, timezone: str) -> list[int]:
  """How many recent chats started in each local hour, for picking a quiet time."""
  rows = (
    db.query(models.Chat.created_at)
    .order_by(models.Chat.created_at.desc())
    .limit(ACTIVITY_SAMPLE)
    .all()
  )
  zone = ZoneInfo(timezone)
  hours = Counter(
    row[0].replace(tzinfo=UTC).astimezone(zone).hour for row in rows if row[0]
  )
  return [hours.get(hour, 0) for hour in range(24)]


def _with_text(run: RunRecord | None) -> dict | None:
  if not run:
    return None
  words = OUTCOMES.get(run["outcome"], OUTCOMES["failed"])
  return {**run, "tone": words.tone, "text": words.text}


def _pending_with_text(pending: PendingStep | None) -> dict | None:
  return {**pending, "text": PENDING_TEXT.get(pending["stage"], "")} if pending else None


def view(db, path: Path | None = None) -> AutoUpdateView:
  state = read_state(path)
  schedule: AutoUpdateSchedule = state["schedule"]
  return AutoUpdateView(
    schedule=schedule.model_dump(mode="json"),
    next_run=iso(next_slot(schedule, now())),
    last_run=_with_text(state.get("last_run")),
    pending=_pending_with_text(state.get("pending")),
    activity_by_hour=chat_activity_by_hour(db, schedule.timezone),
  )
