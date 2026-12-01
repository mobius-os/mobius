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
from typing import Literal, TypedDict
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from app import models
from app.platform_auto_schedule import AutoUpdateSchedule, latest_slot, next_slot
from app.storage_io import atomic_write

log = logging.getLogger("mobius.platform.auto_update")

STATE_PATH = Path("/data/.platform-auto-update.json")
# Settings shows chat activity by hour from this many recent chats.
ACTIVITY_SAMPLE = 500

Outcome = Literal[
  "no_update", "updated", "agent_fixing", "stopped_overlap", "checks_failed",
  "needs_help", "container_ready", "container_started", "restart_postponed",
  "skipped_unfinished", "failed",
]


class RunRecord(TypedDict):
  at: str
  outcome: Outcome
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
  last_run: RunRecord | None
  pending: PendingStep | None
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


def save_schedule(schedule: AutoUpdateSchedule, path: Path | None = None) -> dict:
  """Save the owner's choices. Times already past count as handled, so saving
  at 09:00 a schedule for 03:00 waits for the next 03:00 instead of starting now."""
  state = read_state(path)
  state["schedule"] = schedule
  state["last_handled"] = iso(latest_slot(schedule, now()))
  write_state(state, path)
  return state


def record_run(state: dict, outcome: Outcome, *, target_sha=None, chat_id=None, detail=None) -> RunRecord:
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


def view(db, path: Path | None = None) -> AutoUpdateView:
  state = read_state(path)
  schedule: AutoUpdateSchedule = state["schedule"]
  return AutoUpdateView(
    schedule=schedule.model_dump(mode="json"),
    next_run=iso(next_slot(schedule, now())),
    last_run=state.get("last_run"),
    pending=state.get("pending"),
    activity_by_hour=chat_activity_by_hour(db, schedule.timezone),
  )
