"""Autopilot lifecycle for Contribute PRs — the platform-owned trust anchor.

After the owner clicks Send with autopilot on, or switches following on for a
PR that is already open (confirmed on Möbius's own sheet), the Contribute app's
background cron (job.sh) detects each new review / failing check / conflict and
asks the platform to respond. This module owns the state that decides whether a
response may run and drives the round: the ``ContributionAutopilot`` DB row is
written ONLY here, by the submit endpoints and by the owner's toggle, so nothing
an agent can write (the app ledger, the diff, the worktree) can authorize an
action or forge a claim.

The lifecycle, per (app_id, record_id):

  grant (submit)  ─▶  idle
  /respond  ─▶  claim (state=responding, fresh run_id, 45-min lease) ─▶ spawn round
  agent  ─▶  /update (validated push) / /reply ─▶ /complete ─▶ idle, round logged
  ask mode ─▶ no /update: the round restages a prepared update, the owner's
  Update PR press publishes it, and /complete settles the round as ``prepared``
  crash   ─▶  lease expires ─▶ next retry marks it stale and reclaims it, and the
  recovery pass mirrors the released round onto the ledger
  2 consecutive stale/failed rounds ─▶ escalate (there is no round budget:
  follow-up continues while rounds keep completing)
  escalate ─▶ blocked + human_required warning, claim revoked but grant retained;
  it may carry choices for the owner, whose picks ride with Resume to the next
  round's brief once (contribution_choices.py)
  fresh reviewed repair + cleared warning ─▶ recovery returns the grant to idle
  the check that stopped the round passes again ─▶ the same recovery returns it to idle and
  records a "released" round (Contribute's policy decides; Resume or Pause by the owner also ends it)
  merged / closed ─▶ close_out, autopilot ends

Round identity is the ``run_id`` (a fresh uuid per claim): every agent-called
endpoint must present it, so a zombie agent from a reclaimed round holds a dead
id and can do nothing. The ledger's ``autopilot`` block is a one-way mirror of
this row for the app UI and cron — never read back for enforcement.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, update
from sqlalchemy.orm import Session

from app import chat_writer
from app import contribution_attention
from app import fs_locks, models, providers, settled
from app.chat_start import start_programmatic_chat_turn
from app.config import get_settings
from app.contribution_records import (
  now_iso,
  read_record,
  record_paths,
  write_record,
)
from app.timeutil import now_naive_utc

log = logging.getLogger("mobius.contribution_autopilot")

# One round may hold the claim this long before the sweep treats it as crashed.
LEASE_SECONDS = 45 * 60
# Two consecutive non-productive rounds (stale lease or failed spawn) escalate.
FAILURE_ESCALATION_THRESHOLD = 2
# Cap the mirrored/audit round log so a record can't grow without bound.
MAX_ROUND_LOG = 30
MAX_IGNORED_EVENT_URLS = 20

# Outcomes that settle the claimed attention (reset the failure counter and
# advance the round count/cursor). Public actions prove ``pushed``/``replied``;
# the agent may explicitly settle an exact no-change review as ``handled``.
PRODUCTIVE_OUTCOMES = frozenset({"pushed", "replied"})
# ``prepared`` is an ask-mode round that left a prepared update for the owner's
# Update PR press; the completing route proves it from the record.
SETTLED_OUTCOMES = PRODUCTIVE_OUTCOMES | {"handled", "prepared"}
PUSH_MODES = ("auto", "ask")
ASK_MODE_REFUSAL = (
  "Following on this pull request asks the owner before each push, so a "
  "round cannot push by itself."
)
ASK_MODE_OWNER_ONLY = (
  "Following on this pull request asks the owner before each push, so only "
  "you can publish its update, by pressing Update PR. An agent cannot."
)


# ─────────────────────────── row access ────────────────────────────


def get_row(
  db: Session, app_id: int, record_id: str
) -> models.ContributionAutopilot | None:
  return (
    db.query(models.ContributionAutopilot)
    .filter(
      models.ContributionAutopilot.app_id == app_id,
      models.ContributionAutopilot.record_id == record_id,
    )
    .first()
  )


def stamp_grant(
  db: Session,
  app_id: int,
  record_id: str,
  *,
  head_sha: str | None,
  target_repo: str | None = None,
  target_pr_number: int | None = None,
  target_head_repository: str | None = None,
  target_branch: str | None = None,
  target_repo_path: str | None = None,
  push_mode: str | None = None,
) -> models.ContributionAutopilot:
  """Idempotent grant upsert — the ONLY authorization autopilot consults.

  Called from the submit success path (the request carrying the owner's click)
  and from the owner-confirmed toggle that starts following an open PR.
  A re-send refreshes ``granted_head_sha`` and re-enables a previously paused
  grant, but never wipes the round log or cursor. Without ``push_mode`` (Send)
  a new grant pushes by itself and an existing grant keeps its mode, so a
  re-send cannot widen ask-before-push.
  """
  if push_mode is not None and push_mode not in PUSH_MODES:
    raise ValueError("push_mode must be auto or ask")
  row = get_row(db, app_id, record_id)
  now = now_naive_utc()
  if row is None:
    row = models.ContributionAutopilot(
      app_id=app_id,
      record_id=record_id,
      enabled=True,
      granted_at=now,
      granted_head_sha=head_sha,
      target_repo=target_repo,
      target_pr_number=target_pr_number,
      target_head_repository=target_head_repository,
      target_branch=target_branch,
      target_repo_path=target_repo_path,
      push_mode=push_mode or "auto",
      state="idle",
      rounds_json=[],
      created_at=now,
      updated_at=now,
    )
    db.add(row)
  else:
    if row.state == "blocked":
      _release_claim(row)
      row.rounds_used = 0
      row.consecutive_failures = 0
    row.enabled = True
    row.granted_at = now
    row.granted_head_sha = head_sha
    row.target_repo = target_repo
    row.target_pr_number = target_pr_number
    row.target_head_repository = target_head_repository
    row.target_branch = target_branch
    row.target_repo_path = target_repo_path
    if push_mode is not None:
      row.push_mode = push_mode
    row.updated_at = now
  db.commit()
  return row


def refresh_granted_head(
  db: Session,
  app_id: int,
  record_id: str,
  *,
  head_sha: str,
) -> bool:
  """Advance an existing grant after an owner-approved PR update.

  Unlike ``stamp_grant``, this never creates, re-enables, or retargets a grant.
  It only keeps an already-authorized follow-up loop pinned to the new public
  head after the owner explicitly approves that fast-forward.
  """
  row = get_row(db, app_id, record_id)
  if row is None:
    return False
  row.granted_head_sha = head_sha
  row.updated_at = now_naive_utc()
  db.commit()
  return True


def _lease_expired(row: models.ContributionAutopilot) -> bool:
  return bool(
    row.state == "responding"
    and row.lease_expires_at is not None
    and row.lease_expires_at <= now_naive_utc()
  )


def _release_claim(row: models.ContributionAutopilot) -> None:
  # A head this round pushed through the server-mediated /update is public and
  # proven; keep the grant covering it when the claim is released.
  if row.round_head_sha:
    row.granted_head_sha = row.round_head_sha
  row.state = "idle"
  row.blocked_at = None
  row.run_id = None
  row.attention_key = None
  row.claimed_event_at = None
  row.round_action = None
  row.round_head_sha = None
  row.claimed_at = None
  row.lease_expires_at = None


# ─────────────────────────── claim / rounds ─────────────────────────


def canonical_event_at(value: object) -> str | None:
  """Return one UTC representation suitable for chronological string compare."""
  raw = str(value or "").strip()
  if not raw:
    return None
  try:
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
  except ValueError as exc:
    raise ValueError("event_at must be an ISO-8601 timestamp") from exc
  if parsed.tzinfo is None:
    parsed = parsed.replace(tzinfo=timezone.utc)
  parsed = parsed.astimezone(timezone.utc)
  return parsed.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _claim_match(
  app_id: int, record_id: str, run_id: str,
):
  return and_(
    models.ContributionAutopilot.app_id == app_id,
    models.ContributionAutopilot.record_id == record_id,
    models.ContributionAutopilot.enabled.is_(True),
    models.ContributionAutopilot.state == "responding",
    models.ContributionAutopilot.run_id == run_id,
  )


def _release_values() -> dict:
  return {
    "state": "idle",
    "blocked_at": None,
    "run_id": None,
    "attention_key": None,
    "claimed_event_at": None,
    "round_action": None,
    "round_head_sha": None,
    "claimed_at": None,
    "lease_expires_at": None,
  }


def _append_round_value(row: models.ContributionAutopilot, entry: dict) -> list:
  rounds = list(row.rounds_json or [])
  rounds.append(entry)
  return rounds[-MAX_ROUND_LOG:]


def _nonproductive_entry(
  row: models.ContributionAutopilot, *, outcome: str, summary: str,
) -> dict:
  return {
    "attention_key": row.attention_key,
    "run_id": row.run_id,
    "started_at": row.claimed_at.isoformat() if row.claimed_at else None,
    "finished_at": now_naive_utc().isoformat(),
    "outcome": outcome,
    "summary": summary,
    "head_sha": row.round_head_sha or row.granted_head_sha,
  }


def _reclaim_expired(
  db: Session, row: models.ContributionAutopilot,
) -> tuple[bool, int]:
  """CAS-release one exact expired claim and record its failed round."""
  failures = int(row.consecutive_failures or 0) + 1
  values = {
    **_release_values(),
    # A head this round pushed through the server-mediated /update is public
    # and proven; keep the grant covering it, as complete_round and escalate
    # do.
    **({"granted_head_sha": row.round_head_sha} if row.round_head_sha else {}),
    "rounds_json": _append_round_value(
      row, _nonproductive_entry(
        row, outcome="stale", summary="Round lease expired.",
      ),
    ),
    "consecutive_failures": failures,
    "updated_at": now_naive_utc(),
  }
  head_match = (
    models.ContributionAutopilot.round_head_sha.is_(None)
    if row.round_head_sha is None
    else models.ContributionAutopilot.round_head_sha == row.round_head_sha
  )
  app_id, record_id = row.app_id, row.record_id
  result = db.execute(
    update(models.ContributionAutopilot)
    .where(
      _claim_match(app_id, record_id, str(row.run_id or "")),
      models.ContributionAutopilot.lease_expires_at
      == row.lease_expires_at,
      models.ContributionAutopilot.lease_expires_at <= now_naive_utc(),
      head_match,
    )
    .values(**values)
  )
  db.commit()
  if result.rowcount == 1:
    _note_reclaimed(app_id, record_id)
  return result.rowcount == 1, failures


# Reclaiming runs in a worker thread or inside a route, neither of which may take the
# app-storage lock the ledger write needs. The record that still says "responding" is
# remembered here, and the recovery pass (which runs in the event loop) mirrors it.
_reclaimed_lock = threading.Lock()
_reclaimed: set[tuple[int, str]] = set()


def _note_reclaimed(app_id: int, record_id: str) -> None:
  with _reclaimed_lock:
    _reclaimed.add((app_id, record_id))


async def mirror_reclaimed_leases() -> int:
  """Write the released round onto every record whose lease expired since the last pass.

  The row is released the moment its lease is reclaimed, but the record's mirror kept saying
  "responding" until some later transition rewrote it. Returns the records mirrored.
  """
  with _reclaimed_lock:
    pending = sorted(_reclaimed)
    _reclaimed.clear()
  for app_id, record_id in pending:
    await mirror_to_ledger(app_id, record_id)
  return len(pending)


def sweep_expired_leases(db: Session) -> int:
  """Reclaim every expired round lease, not just the one a fresh claim hits.

  ``claim_for_round`` reclaims lazily, which only fires when a *new* GitHub
  event arrives for the same record. A round that crashed after its claim —
  where the triggering event was the last one — otherwise wedges the record in
  ``responding`` forever, returning 409 to every future respond. This periodic
  sweep (called from ``runtime_supervisors``) frees such rows so the poller's
  retry latch can re-fire the durable attention. Returns rows reclaimed.
  """
  rows = (
    db.query(models.ContributionAutopilot)
    .filter(
      # `enabled` mirrors the CAS in `_claim_match`: a disabled row can never
      # be reclaimed by it, so including one here would retry forever.
      models.ContributionAutopilot.enabled.is_(True),
      models.ContributionAutopilot.state == "responding",
      models.ContributionAutopilot.lease_expires_at.isnot(None),
      models.ContributionAutopilot.lease_expires_at <= now_naive_utc(),
    )
    .all()
  )
  reclaimed = 0
  for row in rows:
    ok, _failures = _reclaim_expired(db, row)
    if ok:
      reclaimed += 1
  return reclaimed


def claim_for_round(
  db: Session,
  app_id: int,
  record_id: str,
  *,
  attention_key: str,
  event_at: str | None,
) -> dict:
  """Attempt to claim the record for one response round.

  Returns a verdict dict with a ``status`` of:
    - ``"granted"`` (+ ``run_id``, ``row``): claim taken, caller may spawn.
    - ``"not_granted"``: no active grant (no row / paused) — classic flow.
    - ``"blocked"``: an escalation still awaits a reviewed resolution.
    - ``"duplicate"``: this attention was already handled or is in flight.
    - ``"busy"``: a live (non-expired) round holds the claim.
    - ``"escalate"`` (+ ``reason``): repeated failed rounds — caller escalates.

  A crashed round (expired lease) is reclaimed here: its stale round is logged
  and the failure counter advanced before the fresh claim is taken.
  """
  claimed_event = canonical_event_at(event_at)
  for _attempt in range(4):
    db.expire_all()
    row = get_row(db, app_id, record_id)
    if row is None or not row.enabled:
      return {"status": "not_granted"}
    if row.state == "blocked":
      return {"status": "blocked"}
    if row.last_handled_attention_key == attention_key:
      return {"status": "duplicate"}
    if (
      claimed_event
      and row.last_handled_event_at
      and claimed_event <= row.last_handled_event_at
    ):
      return {"status": "duplicate"}
    if row.state == "responding":
      if not _lease_expired(row):
        return {
          "status": "duplicate"
          if row.attention_key == attention_key else "busy"
        }
      reclaimed, failures = _reclaim_expired(db, row)
      if not reclaimed:
        continue
      if failures >= FAILURE_ESCALATION_THRESHOLD:
        return {"status": "escalate", "reason": "stale_rounds"}
      continue
    if int(row.consecutive_failures or 0) >= FAILURE_ESCALATION_THRESHOLD:
      # A periodic lease sweep may have reclaimed the expired row before this
      # request arrived. Preserve the same escalation verdict as inline reclaim
      # instead of granting an unbounded sequence of crash/retry rounds.
      return {"status": "escalate", "reason": "stale_rounds"}

    now = now_naive_utc()
    run_id = uuid.uuid4().hex
    cursor_match = (
      models.ContributionAutopilot.last_handled_event_at.is_(None)
      if row.last_handled_event_at is None
      else models.ContributionAutopilot.last_handled_event_at
      == row.last_handled_event_at
    )
    key_match = (
      models.ContributionAutopilot.last_handled_attention_key.is_(None)
      if row.last_handled_attention_key is None
      else models.ContributionAutopilot.last_handled_attention_key
      == row.last_handled_attention_key
    )
    result = db.execute(
      update(models.ContributionAutopilot)
      .where(
        models.ContributionAutopilot.app_id == app_id,
        models.ContributionAutopilot.record_id == record_id,
        models.ContributionAutopilot.enabled.is_(True),
        models.ContributionAutopilot.state == "idle",
        cursor_match,
        key_match,
      )
      .values(
        state="responding",
        run_id=run_id,
        attention_key=attention_key,
        claimed_event_at=claimed_event,
        round_action=None,
        round_head_sha=None,
        claimed_at=now,
        lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
        updated_at=now,
      )
    )
    db.commit()
    if result.rowcount == 1:
      db.expire_all()
      return {
        "status": "granted", "run_id": run_id,
        "row": get_row(db, app_id, record_id),
      }
  return {"status": "busy"}


def verify_claim(
  row: models.ContributionAutopilot | None, run_id: str | None
) -> bool:
  """True iff a live round with this exact run_id holds the claim."""
  return bool(
    row is not None
    and row.enabled
    and row.state == "responding"
    and run_id
    and row.run_id == run_id
    and not _lease_expired(row)
  )


def record_action(
  db: Session,
  app_id: int,
  record_id: str,
  *,
  run_id: str,
  action: str,
  head_sha: str | None = None,
  public_event_url: str | None = None,
) -> bool:
  """Bind a successful server-mediated public action to the live claim."""
  if action not in PRODUCTIVE_OUTCOMES:
    return False
  # The agent normally calls action endpoints serially, but the public boundary
  # must not depend on that courtesy. Compare the fields we read so concurrent
  # replies append both exact event URLs and a reply can never overwrite the
  # stronger ``pushed`` outcome. The loser refreshes and retries.
  for _attempt in range(4):
    db.expire_all()
    row = get_row(db, app_id, record_id)
    if not verify_claim(row, run_id):
      return False
    old_action = row.round_action
    old_ignored = row.ignored_event_urls_json
    recorded = (
      "pushed" if action == "pushed" or old_action == "pushed"
      else "replied"
    )
    values = {
      "round_action": recorded,
      "updated_at": now_naive_utc(),
    }
    if head_sha and action == "pushed":
      values["round_head_sha"] = head_sha
    if public_event_url and action == "replied":
      ignored = list(old_ignored or [])
      if public_event_url not in ignored:
        ignored.append(public_event_url)
      values["ignored_event_urls_json"] = ignored[-MAX_IGNORED_EVENT_URLS:]
    action_match = (
      models.ContributionAutopilot.round_action.is_(None)
      if old_action is None
      else models.ContributionAutopilot.round_action == old_action
    )
    ignored_match = (
      models.ContributionAutopilot.ignored_event_urls_json.is_(None)
      if old_ignored is None
      else models.ContributionAutopilot.ignored_event_urls_json == old_ignored
    )
    result = db.execute(
      update(models.ContributionAutopilot)
      .where(
        _claim_match(app_id, record_id, run_id),
        models.ContributionAutopilot.lease_expires_at == row.lease_expires_at,
        action_match,
        ignored_match,
      )
      .values(**values)
    )
    db.commit()
    if result.rowcount == 1:
      return True
  return False


def complete_round(
  db: Session,
  app_id: int,
  record_id: str,
  *,
  run_id: str,
  outcome: str,
  summary: str,
  head_sha: str | None = None,
  event_at: str | None = None,
  prepared_update: bool = False,
) -> dict:
  """Finalize a round the agent claims to have completed.

  ``event_at`` is accepted for compatibility but deliberately ignored: the
  cursor advances only to the canonical timestamp stored by the claim.
  Requires the live claim's run_id. Settled outcomes reset the failure counter,
  bump ``rounds_used``, and advance the handled-event cursor; a failed round
  counts toward escalation. Public action endpoints prove ``pushed`` and
  ``replied``; ``handled`` is reserved for an exact no-change review.
  ``prepared`` settles an ask-mode round only when the caller proved
  (``prepared_update``) that the record now waits as a prepared update. Returns
  ``{"status": "ok"|"stale", "escalate": bool, "productive": bool}``, plus the round's
  ``attention_key`` when it settled.
  """
  row = get_row(db, app_id, record_id)
  if not verify_claim(row, run_id):
    return {"status": "stale", "escalate": False, "productive": False}

  recorded_outcome = _settled_outcome(row, outcome, prepared_update)
  productive = recorded_outcome in SETTLED_OUTCOMES
  entry = {
    "attention_key": row.attention_key,
    "run_id": run_id,
    "started_at": row.claimed_at.isoformat() if row.claimed_at else None,
    "finished_at": now_naive_utc().isoformat(),
    "outcome": recorded_outcome,
    "summary": str(summary or "")[:2000],
    "head_sha": row.round_head_sha or row.granted_head_sha,
  }
  escalate = False
  values = {
    **_release_values(),
    "rounds_json": _append_round_value(row, entry),
    "updated_at": now_naive_utc(),
  }
  if productive:
    values["consecutive_failures"] = 0
    values["rounds_used"] = int(row.rounds_used or 0) + 1
    if row.round_head_sha:
      values["granted_head_sha"] = row.round_head_sha
    if row.claimed_event_at:
      values["last_handled_event_at"] = row.claimed_event_at
    values["last_handled_attention_key"] = row.attention_key
  else:
    failures = int(row.consecutive_failures or 0) + 1
    values["consecutive_failures"] = failures
    escalate = failures >= FAILURE_ESCALATION_THRESHOLD
  result = db.execute(
    update(models.ContributionAutopilot)
    .where(
      _claim_match(app_id, record_id, run_id),
      models.ContributionAutopilot.lease_expires_at
      == row.lease_expires_at,
    )
    .values(**values)
  )
  db.commit()
  if result.rowcount != 1:
    return {"status": "stale", "escalate": False, "productive": False}
  return {
    "status": "ok", "escalate": escalate, "productive": productive,
    "attention_key": entry["attention_key"],
  }


def _settled_outcome(
  row: models.ContributionAutopilot, outcome: str, prepared_update: bool,
) -> str:
  """The outcome the round log records, from proof rather than agent prose.

  Public action endpoints, not the caller, decide whether a push or reply
  happened. A no-change review is different: the claimed agent may settle the
  exact attention item as ``handled`` without manufacturing public noise. Any
  successful public action still wins over that caller-declared outcome.
  """
  # A proven prepared update is what the owner must act on next, so it
  # outranks a reply made in the same round. Ask mode never records a push.
  if outcome == "prepared" and prepared_update and row.push_mode == "ask":
    return "prepared"
  if row.round_action in PRODUCTIVE_OUTCOMES:
    return row.round_action
  return "handled" if outcome == "handled" else "failed"


def record_spawn_failure(
  db: Session, app_id: int, record_id: str, *, run_id: str, summary: str
) -> bool:
  """A round that could not start (chat busy, provider down). Returns escalate?"""
  row = get_row(db, app_id, record_id)
  if not verify_claim(row, run_id):
    return False
  failures = int(row.consecutive_failures or 0) + 1
  result = db.execute(
    update(models.ContributionAutopilot)
    .where(
      _claim_match(app_id, record_id, run_id),
      models.ContributionAutopilot.lease_expires_at == row.lease_expires_at,
    )
    .values(
      **_release_values(),
      rounds_json=_append_round_value(
        row, _nonproductive_entry(row, outcome="failed", summary=summary),
      ),
      consecutive_failures=failures,
      updated_at=now_naive_utc(),
    )
  )
  db.commit()
  return result.rowcount == 1 and failures >= FAILURE_ESCALATION_THRESHOLD


def release_for_retry(
  db: Session, app_id: int, record_id: str, *, run_id: str,
) -> bool:
  """Drop a just-taken claim without logging a round (spawn declined cleanly)."""
  row = get_row(db, app_id, record_id)
  if not verify_claim(row, run_id):
    return False
  result = db.execute(
    update(models.ContributionAutopilot)
    .where(
      _claim_match(app_id, record_id, run_id),
      models.ContributionAutopilot.lease_expires_at == row.lease_expires_at,
    )
    .values(**_release_values(), updated_at=now_naive_utc())
  )
  db.commit()
  return result.rowcount == 1


def consume_owner_choices(
  db: Session, app_id: int, record_id: str, *, run_id: str,
) -> bool:
  """Drop the owner's picks once the round holding ``run_id`` has been briefed.

  They are used once. Not before the round started: a busy chat releases the
  claim for a retry, and the retry must still carry them. A round the owner
  revoked meanwhile (Pause, or Resume with new picks) leaves them alone.
  """
  result = db.execute(
    update(models.ContributionAutopilot)
    .where(_claim_match(app_id, record_id, run_id))
    .values(owner_choices_json=None)
  )
  db.commit()
  return result.rowcount == 1


def set_enabled(
  db: Session, app_id: int, record_id: str, enabled: bool,
  *, push_mode: str | None = None, owner_choices: list[dict] | None = None,
) -> models.ContributionAutopilot | None:
  """Owner Pause/Resume. Resume clears escalation state and the round count.

  ``push_mode`` changes how an existing grant pushes; the caller has spent the
  owner's confirmation for it. Either way the live claim is released, so a
  round started under the old mode cannot act under the new one.

  ``owner_choices`` are the owner's resolved answers to a hand-back
  (``contribution_choices.resolve_picks``), kept for the next round's brief.
  Pause drops any still waiting; a Resume without them leaves them be.
  """
  if push_mode is not None and push_mode not in PUSH_MODES:
    raise ValueError("push_mode must be auto or ask")
  row = get_row(db, app_id, record_id)
  if row is None:
    return None
  row.enabled = bool(enabled)
  if push_mode is not None:
    row.push_mode = push_mode
  if enabled:
    _release_claim(row)
    row.rounds_used = 0
    row.consecutive_failures = 0
    if owner_choices is not None:
      row.owner_choices_json = owner_choices
  else:
    # Pause revokes future calls under the live run_id. A public request already
    # executing may still finish, but resume always starts with fresh authority
    # and a zombie round can never become valid again.
    _release_claim(row)
    row.owner_choices_json = None
  row.updated_at = now_naive_utc()
  # The owner has taken control (paused or resumed), so the chat no longer needs
  # their attention. Land the state and visibility together.
  stage_followup_drawer_hidden(db, row, True)
  db.commit()
  return row


def close_out(db: Session, app_id: int, record_id: str) -> None:
  """Terminal cleanup once the PR merges/closes: end autopilot, drop the claim."""
  row = get_row(db, app_id, record_id)
  if row is None:
    return
  _release_claim(row)
  row.enabled = False
  row.owner_choices_json = None
  row.updated_at = now_naive_utc()
  # PR merged/closed: the round is over for good, so hide the chat again.
  stage_followup_drawer_hidden(db, row, True)
  db.commit()


def escalate(db: Session, app_id: int, record_id: str) -> bool:
  """Block this grant without changing the owner's on/off choice."""
  row = get_row(db, app_id, record_id)
  if row is None:
    return False
  now = now_naive_utc()
  result = db.execute(
    update(models.ContributionAutopilot)
    .where(
      models.ContributionAutopilot.app_id == app_id,
      models.ContributionAutopilot.record_id == record_id,
      models.ContributionAutopilot.enabled.is_(True),
      models.ContributionAutopilot.state != "blocked",
      models.ContributionAutopilot.updated_at == row.updated_at,
    )
    .values({
      **_release_values(),
      # A head this round pushed through the server-mediated /update is public and proven;
      # keep the grant covering it, as complete_round does.
      **({"granted_head_sha": row.round_head_sha} if row.round_head_sha else {}),
      # Keep the exact interrupted event so recovery can settle it without
      # replaying the same warning. Its run_id is still irrevocably released.
      "attention_key": row.attention_key,
      "claimed_event_at": row.claimed_event_at,
      "state": "blocked",
      "blocked_at": now,
      "consecutive_failures": 0,
      "updated_at": now,
    })
  )
  won = result.rowcount == 1
  if won:
    # The one moment an autopilot chat needs the owner: surface it in the drawer.
    # Staged into THIS transaction on purpose. The UPDATE above is gated on
    # ``state != blocked``, so it wins exactly once and no retry can ever
    # re-run it; surfacing the chat in a second transaction would let a crash or
    # a locked commit in between leave the record escalated but the chat hidden,
    # with nothing able to repair it.
    stage_followup_drawer_hidden(db, get_row(db, app_id, record_id), False)
  db.commit()
  return won


# ─────────────────────────── ledger mirror ──────────────────────────


def mirror_block(row: models.ContributionAutopilot) -> dict:
  """The display-only ``autopilot`` block the ledger record mirrors.

  Plain data for the app UI + cron. Round summaries stay plain text; the app
  renders them without markdown (they may quote untrusted reviewer text).
  """
  rounds = list(row.rounds_json or [])
  last = rounds[-1] if rounds else None
  return {
    "enabled": bool(row.enabled),
    "granted_at": row.granted_at.isoformat() if row.granted_at else None,
    "state": row.state,
    "push_mode": row.push_mode or "auto",
    "rounds_used": int(row.rounds_used or 0),
    "last_round": last,
    "rounds": rounds,
    "ignored_event_urls": list(row.ignored_event_urls_json or []),
  }


async def mirror_to_ledger(app_id: int, record_id: str) -> None:
  """Write the current DB row's mirror block into the ledger record.

  Best-effort and self-locking: acquires the app storage lock, reads the record,
  overlays only the ``autopilot`` block, writes it back. A missing record (agent
  dropped it) or any IO error is swallowed — the mirror is a cache the next
  transition/cron pass re-writes. Callers MUST NOT already hold the app storage
  lock. Reads the row on its own short-lived session so it never touches the
  caller's transaction.
  """
  from app.database import SessionLocal
  def _write() -> None:
    db = SessionLocal()
    try:
      row = get_row(db, app_id, record_id)
      if row is None:
        return
      block = mirror_block(row)
    finally:
      db.close()
    record_path, _ = record_paths(app_id, record_id)
    try:
      record = read_record(record_path)
    except Exception:
      return
    if record.get("autopilot") == block:
      # A rewrite would still bump the record's version and notify its
      # watchers, so incremental readers re-read it and the scheduled job
      # treated a refused terminal cleanup as new work on every pass.
      return
    record["autopilot"] = block
    try:
      write_record(record_path, record)
    except Exception:
      log.debug("mirror write failed app=%s rec=%s", app_id, record_id,
                exc_info=True)

  try:
    async with fs_locks.app_storage_lock(app_id):
      await settled.run_settled(_write)
  except Exception:
    log.debug("mirror_to_ledger failed app=%s rec=%s", app_id, record_id,
              exc_info=True)


async def set_ledger_attention(
  app_id: int, record_id: str, attention: dict | None, *, needs_attention: bool,
) -> dict | None:
  """Atomically overlay ``human_required`` attention onto the ledger."""
  def _write() -> dict | None:
    record_path, _ = record_paths(app_id, record_id)
    try:
      record = read_record(record_path)
    except Exception:
      return None
    record["needs_attention"] = bool(needs_attention)
    record["attention"] = attention
    record["updated_at"] = now_iso()
    try:
      write_record(record_path, record)
    except Exception:
      return None
    return record

  async with fs_locks.app_storage_lock(app_id):
    return await settled.run_settled(_write)


async def clear_ledger_attention(
  app_id: int, record_id: str, flags: list[str], *, untyped: bool = False, shown_only: bool = False,
  key: str | None = None,
) -> bool:
  """Clear only the named attention flags from the ledger record; every other flag stays.

  The owner's Resume answers an escalation, a finished round answers the GitHub reason it
  claimed (`key`): neither may wipe what the other owns, and a round never clears a reason it
  did not handle. Writes nothing when no named flag is there.
  """
  def _write() -> bool:
    record_path, _ = record_paths(app_id, record_id)
    try:
      record = read_record(record_path)
    except Exception:
      return False
    if not contribution_attention.clear_flags(
      record, flags, untyped=untyped, shown_only=shown_only, key=key,
    ):
      return False
    record["updated_at"] = now_iso()
    try:
      write_record(record_path, record)
    except Exception:
      return False
    return True

  async with fs_locks.app_storage_lock(app_id):
    return await settled.run_settled(_write)


# ─────────────────────────── chat spawn ─────────────────────────────


def stage_followup_drawer_hidden(
  db: Session, row: "models.ContributionAutopilot | None", hidden: bool,
) -> None:
  """Stage the drawer visibility flip without committing.

  Autopilot chats are ordinary owner chats that stay hidden from the drawer
  except while an escalation is waiting on the owner. This flips the explicit
  ``drawer_hidden`` bit that ``_visible_in_owner_drawer`` honors, so routine
  self-resolving rounds never clutter the chat list. Best-effort: a missing row
  or chat just means there is nothing to toggle.

  Callers stage the flip inside the transition's transaction so visibility
  cannot disagree with the state change that motivated it.
  """
  if row is None or not row.followup_chat_id:
    return
  chat = (
    db.query(models.Chat)
    .filter(models.Chat.id == row.followup_chat_id)
    .first()
  )
  if chat is None:
    return
  settings = dict(chat.agent_settings_json or {})
  if settings.get("drawer_hidden") == bool(hidden):
    return
  settings["drawer_hidden"] = bool(hidden)
  # Reassign the whole dict so SQLAlchemy tracks the JSON column mutation.
  chat.agent_settings_json = settings


def ensure_followup_chat(
  db: Session,
  app_id: int,
  record_id: str,
  *,
  title: str,
  provider: str,
  model: str,
  effort: str | None,
) -> str | None:
  """Return the record's dedicated autopilot chat id, creating it once.

  Reuse preserves one provider/model conversation identity. A changed provider
  or model starts a fresh hidden chat instead of mutating a transcript or
  provider session in place. Effort is deliberately a per-turn policy inside
  one provider/model identity, so a same-model background-setting change is
  applied to the idle reusable chat. Returns None if there is no autopilot row
  (which should not happen on the claimed path).
  """
  row = get_row(db, app_id, record_id)
  if row is None:
    return None
  selection = providers.snapshot_chat_agent_settings(
    get_settings().data_dir,
    provider,
    model=model,
    effort=effort,
    fallback_model=providers.default_model(provider, background=True),
  )
  if selection is None:
    raise RuntimeError("Autopilot resolved no explicit model for its follow-up chat")

  if row.followup_chat_id:
    existing = (
      db.query(models.Chat)
      .filter(
        models.Chat.id == row.followup_chat_id,
        models.Chat.deleted_at.is_(None),
        models.Chat.created_by_app_id.is_(None),
      )
      .first()
    )
    if existing is not None:
      settings = dict(existing.agent_settings_json or {})
      identity_changed = (
        existing.provider != provider
        or settings.get("model") != selection["model"]
      )
      if not identity_changed:
        # Effort is not provider-session identity. Apply the owner's current
        # same-model background policy while retaining visibility metadata and
        # the accumulated transcript.
        for key in ("effort", "effort_by_provider"):
          if key in selection:
            settings[key] = selection[key]
          else:
            settings.pop(key, None)
        if settings != (existing.agent_settings_json or {}):
          existing.agent_settings_json = settings
          db.commit()
        return existing.id

      # The previous conversation remains durable history but must not surface
      # as an orphaned escalation after the record moves to a new identity.
      settings["drawer_hidden"] = True
      existing.agent_settings_json = settings

  chat = chat_writer.create_chat(
    id=str(uuid.uuid4()),
    title=title,
    messages=[],
    pending_messages=[],
    provider=provider,
    created_by_app_id=None,
    agent_settings_json={**selection, "drawer_hidden": True},
  )
  db.add(chat)
  row.followup_chat_id = chat.id
  row.updated_at = now_naive_utc()
  db.commit()
  db.refresh(chat)
  return chat.id


def resolve_round_choice(db: Session, *, prefer_provider: str | None = None) -> dict:
  """Concrete provider/model/effort for unattended follow-up rounds.

  Walks the owner's background-agents list to the first provider with usage
  quota (``resolve_background_provider``), so a limited primary actually fails
  over instead of parking every round. ``prefer_provider`` keeps a reused
  follow-up chat on its current provider while that provider is still within
  quota, so a transient limit blip elsewhere does not fragment the autopilot
  transcript onto a fresh chat.
  """
  from app.background_agents import resolve_background_chat_choice

  data_dir = get_settings().data_dir
  choice = resolve_background_chat_choice(
    data_dir, db, prefer_provider=prefer_provider,
  )
  return {"provider": choice["provider"], **choice["agent_settings"]}


async def spawn_round_turn(
  db: Session, chat_id: str, *, title: str, content: str, provider: str,
) -> bool:
  """Start a follow-up round turn in the dedicated chat.

  Unlike app conflict chats, Autopilot deliberately reuses a non-empty idle chat
  so rounds accumulate in one place.  Eligibility stays here while the shared
  programmatic-start boundary owns the turn lifecycle.  A busy chat is retried
  on the next cron pass, so rounds never stack into the pending queue.
  """
  from app.chat import is_chat_running
  from app.run_state import has_running_run

  chat = (
    db.query(models.Chat)
    .filter(models.Chat.id == chat_id, models.Chat.deleted_at.is_(None))
    .first()
  )
  if (
    chat is None
    or has_running_run(db, chat_id)
    or is_chat_running(chat_id)
  ):
    return False
  return await start_programmatic_chat_turn(
    chat_id=chat_id,
    title=title,
    content=content,
    provider=provider,
  )
