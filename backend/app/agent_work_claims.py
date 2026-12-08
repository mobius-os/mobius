"""Atomic workspace ownership for work shared by otherwise independent chats."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import hashlib
import re
import uuid

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models
from app.context_budget import CLAIM_SUMMARY_CHARS, CLAIM_TEXT_CHARS, excerpt
from app.decision_cards import fence_owner
from app.goal_dependencies import pending_follow_predicate
from app.timeutil import now_naive_utc
from app.goal_dependency_sources import stage_follow_claim, stage_stamp_claim_outcome


# `#` and `+` appear naturally in PR references such as `mobius-os/mobius#1365`.
WORK_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9:._/@#+-]{2,255}$")


class WorkReport(BaseModel):
  """Author-supplied reader summary, separate from full technical evidence."""

  model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
  purpose: str = Field(min_length=1, max_length=160)
  result: str = Field(min_length=1, max_length=280)
  next_step: str | None = Field(default=None, min_length=1, max_length=200)


def clean_work_key(value: str) -> str:
  key = value.strip()
  if not WORK_KEY_RE.fullmatch(key):
    raise ValueError(
      "work_key must be 3-256 lowercase letters, numbers, or : . _ / @ # + -"
    )
  return key


def _goal_id(db: Session, chat_id: str, run_id: str) -> str | None:
  # A turn may offer a new approval after completing its Goal. The new action
  # is chat-owned, not old work for that Goal's settlement to release.
  return db.query(models.ChatRun.goal_id).join(
    models.ChatGoal, models.ChatGoal.id == models.ChatRun.goal_id,
  ).filter(
    models.ChatRun.id == run_id,
    models.ChatRun.chat_id == chat_id,
    models.ChatGoal.chat_id == chat_id,
    models.ChatGoal.status == "open",
  ).scalar()


# A claim's texts are stored whole. Where Möbius repeats them (claim tool
# results, transfer and dependency notices) a longer text is a marked excerpt
# naming read_work_claim with the digest of that exact text. A claim's texts
# change as it is refreshed, transferred, released and re-acquired, so the
# read returns the text with that digest or refuses; it never substitutes
# another holder's text.
CLAIM_TEXT_FIELDS = ("summary", "takeover_reason", "outcome")


def claim_text_digest(value: str) -> str:
  return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def claim_text(value: str | None, work_key: str | None, field: str) -> str | None:
  if not isinstance(value, str):
    return value
  limit = CLAIM_SUMMARY_CHARS if field == "summary" else CLAIM_TEXT_CHARS
  read_full = (
    f"read_work_claim(work_key={work_key}, field={field}, "
    f"digest={claim_text_digest(value)}) pages the full text"
    if work_key else "the work claim keeps the full text"
  )
  return excerpt(value, limit, read_full)


def read_claim_text(
  db: Session, *, owner_id: int, chat_id: str, work_key: str, field: str,
  digest: str | None = None,
) -> str:
  """One claim text whole: the exact text a marker's digest names.

  The claim's current text is one source. A follower's dependency keeps the
  summary and outcome stamped for its exact acquisition, so a dependency
  notice's text stays readable after the claim moves on. Without a digest the
  claim's current text is returned.
  """
  if field not in CLAIM_TEXT_FIELDS:
    raise ValueError(f"field must be one of: {', '.join(CLAIM_TEXT_FIELDS)}")
  key = clean_work_key(work_key)
  row = db.query(models.AgentWorkClaim).filter(
    models.AgentWorkClaim.owner_id == owner_id,
    models.AgentWorkClaim.work_key == key,
  ).first()
  current = getattr(row, field) if row is not None else None
  if digest is None:
    if not current:
      raise LookupError(f"This work claim has no {field}.")
    return current
  if current and claim_text_digest(current) == digest:
    return current
  if field != "takeover_reason" and row is not None:
    for (outcome,) in db.query(models.GoalDependency.outcome_json).filter(
      models.GoalDependency.waiting_chat_id == chat_id,
      models.GoalDependency.target_kind == "claim_acquisition",
      models.GoalDependency.target_claim_id == row.id,
    ).all():
      text = outcome.get(field) if isinstance(outcome, dict) else None
      if (isinstance(text, str) and outcome.get("work_key") == key
          and claim_text_digest(text) == digest):
        return text
  raise LookupError(
    f"The {field} that excerpt named is no longer stored: the claim was "
    "updated, transferred or re-acquired since. The excerpt is what remains."
  )


def _serialize(db: Session, row: models.AgentWorkClaim, state: str) -> dict:
  title = db.query(models.Chat.title).filter(
    models.Chat.id == row.owner_chat_id,
  ).scalar()
  result = {
    "id": row.id,
    "work_key": row.work_key,
    "summary": claim_text(row.summary, row.work_key, "summary"),
    "state": state,
    "owner_chat_id": row.owner_chat_id,
    "owner_name": title or row.owner_chat_id or "Deleted chat",
    "owner_goal_id": row.owner_goal_id,
    "revision": row.revision,
    "acquisition_id": row.acquisition_id,
    "notification_pending": pending_transfer_notices(db, claim_id=row.id).first() is not None,
    "transfer_notice_revision": row.transfer_notice_revision,
    "takeover_reason": claim_text(row.takeover_reason, row.work_key, "takeover_reason"),
    "completed_at": row.completed_at.isoformat() if row.completed_at else None,
    "outcome": claim_text(row.outcome, row.work_key, "outcome"),
    "work_report": row.work_report,
  }
  if state == "held_by_peer":
    result["next_action"] = (
      "Do not duplicate this exact action. Reconcile your own Goal now: "
      "continue any independent work and settle the overlapping plan task, "
      "or explicitly transfer the broader outcome. Following this claim does "
      "not transfer ownership of your whole Goal."
    )
  return result


def _follow(db: Session, row: models.AgentWorkClaim, *, chat_id: str,
            run_id: str) -> str:
  return stage_follow_claim(db, row, chat_id=chat_id, run_id=run_id)


def _stage_goal_owner_change(db: Session, row: models.AgentWorkClaim, *,
                             previous: str, previous_run_id: str,
                             previous_goal_id: str | None) -> str:
  """Move executor responsibility, preserving every other exact Goal edge.

  Caller holds the tenant graph fence and has staged the claim's new owner.
  A same-chat Goal rebind is the same graph transition as a cross-chat transfer.
  """
  goal_id, chat_id = row.owner_goal_id, row.owner_chat_id
  now = now_naive_utc()
  # Existing subscribers change source owner too. Check every affected edge,
  # not just the reverse link newly created for the former executor.
  from app.goal_dependency_sources import _direct_cycle
  if goal_id:
    follower_goals = db.query(models.GoalDependency.waiting_goal_id).filter(
      models.GoalDependency.target_acquisition_id == row.acquisition_id,
      models.GoalDependency.waiting_goal_id != goal_id,
      pending_follow_predicate(),
    ).all()
    if any(_direct_cycle(db, waiting_goal_id=follower_goal, source_goal_id=goal_id)
           for (follower_goal,) in follower_goals):
      db.rollback()
      raise ValueError("Transfer would create a direct Goal dependency cycle.")
  db.query(models.GoalDependency).filter(
    models.GoalDependency.target_acquisition_id == row.acquisition_id,
    pending_follow_predicate(),
  ).update({models.GoalDependency.target_chat_id: chat_id}, synchronize_session=False)
  # Only the acquiring Goal becomes executor. Other Goals in the same chat
  # remain subscribed, even when the acquisition completes before transfer out.
  db.query(models.GoalDependency).filter(
    models.GoalDependency.target_acquisition_id == row.acquisition_id,
    models.GoalDependency.waiting_goal_id == goal_id,
    pending_follow_predicate(),
  ).update({models.GoalDependency.owner_suppressed_at: now}, synchronize_session=False)
  previous_follow_status = "no_open_top_level_goal"
  if previous_goal_id and previous_goal_id != goal_id:
    previous_follow_status = stage_follow_claim(db, row, chat_id=previous,
      run_id=previous_run_id, waiting_goal_id=previous_goal_id, restore_owner_follow=True)
    if previous_follow_status not in {"followed", "result_owed", "no_open_top_level_goal", "withdrawn"}:
      db.rollback()
      if previous_follow_status == "direct_cycle":
        raise ValueError("Transfer would create a direct Goal dependency cycle.")
      raise ValueError("Transfer cannot preserve the former Goal's follow: " + previous_follow_status)
  return previous_follow_status


def stage_adopt_pre_goal_claims(db: Session, run: models.ChatRun) -> None:
  """Bind only this promoting attempt's exact open acquisitions to its Goal.

  The writer holds the owner graph fence and commits adoption with promotion.
  Sharing a chat or even a causal root with an earlier attempt is insufficient;
  that work needs an explicit claim refresh instead.
  """
  for row in db.query(models.AgentWorkClaim).filter(
    models.AgentWorkClaim.owner_chat_id == run.chat_id,
    models.AgentWorkClaim.owner_run_id == run.id,
    models.AgentWorkClaim.owner_goal_id.is_(None),
    models.AgentWorkClaim.acquisition_id.is_not(None),
    models.AgentWorkClaim.completed_at.is_(None),
    models.AgentWorkClaim.released_at.is_(None),
  ).populate_existing().all():
    changed = db.query(models.AgentWorkClaim).filter(
      models.AgentWorkClaim.id == row.id,
      models.AgentWorkClaim.acquisition_id == row.acquisition_id,
      models.AgentWorkClaim.revision == row.revision,
      models.AgentWorkClaim.owner_chat_id == run.chat_id,
      models.AgentWorkClaim.owner_run_id == run.id,
      models.AgentWorkClaim.owner_goal_id.is_(None),
      models.AgentWorkClaim.completed_at.is_(None),
      models.AgentWorkClaim.released_at.is_(None),
    ).update({models.AgentWorkClaim.owner_goal_id: run.goal_id,
              models.AgentWorkClaim.updated_at: now_naive_utc()}, synchronize_session=False)
    if changed != 1:
      raise ValueError("The claim changed during Goal adoption.")
    db.refresh(row)
    _stage_goal_owner_change(db, row, previous=run.chat_id,
      previous_run_id=run.id, previous_goal_id=None)


def claim_work(
  db: Session,
  *,
  owner_id: int,
  chat_id: str,
  run_id: str,
  work_key: str,
  summary: str,
  takeover_reason: str | None = None,
  expected_owner_chat_id: str | None = None,
) -> dict:
  """Acquire first claim, observe its owner, or deliberately transfer it."""
  key = clean_work_key(work_key)
  clean_summary = summary.strip()
  if not clean_summary:
    raise ValueError("summary must not be blank")
  reason = takeover_reason.strip() if takeover_reason else None
  # A takeover must explain itself; ten characters rules out "x" or "ok".
  if reason is not None and len(reason) < 10:
    raise ValueError("takeover_reason must be at least 10 characters")
  row = db.query(models.AgentWorkClaim).filter(
    models.AgentWorkClaim.owner_id == owner_id,
    models.AgentWorkClaim.work_key == key,
  ).first()
  if row is None:
    # Promotion shares this fence: either it adopts the committed acquisition
    # or this write snapshots the Goal it has already attached to the run.
    fence_owner(db, owner_id)
    goal_id = _goal_id(db, chat_id, run_id)
    row = models.AgentWorkClaim(
      id=str(uuid.uuid4()), owner_id=owner_id, work_key=key,
      summary=clean_summary, owner_chat_id=chat_id, owner_run_id=run_id,
      owner_goal_id=goal_id, acquisition_id=uuid.uuid4().hex,
    )
    db.add(row)
    try:
      db.commit()
      db.refresh(row)
      return _serialize(db, row, "claimed")
    except IntegrityError:
      # Another chat won the same first-claim race.
      db.rollback()
      row = db.query(models.AgentWorkClaim).filter(
        models.AgentWorkClaim.owner_id == owner_id,
        models.AgentWorkClaim.work_key == key,
      ).one()

  if row.completed_at is not None:
    return _serialize(db, row, "completed")
  if row.released_at is not None:
    fence_owner(db, owner_id)
    goal_id = _goal_id(db, chat_id, run_id)
    previous_revision = row.revision
    next_revision = previous_revision + 1
    now = now_naive_utc()
    changed = db.query(models.AgentWorkClaim).filter(
      models.AgentWorkClaim.id == row.id,
      models.AgentWorkClaim.revision == previous_revision,
      models.AgentWorkClaim.released_at.is_not(None),
      models.AgentWorkClaim.completed_at.is_(None),
    ).update({
      models.AgentWorkClaim.summary: clean_summary,
      models.AgentWorkClaim.owner_chat_id: chat_id,
      models.AgentWorkClaim.owner_run_id: run_id,
      models.AgentWorkClaim.owner_goal_id: goal_id,
      models.AgentWorkClaim.previous_owner_chat_id: None,
      models.AgentWorkClaim.takeover_reason: None,
      models.AgentWorkClaim.released_at: None,
      models.AgentWorkClaim.outcome: None,
      models.AgentWorkClaim.work_report: None,
      models.AgentWorkClaim.acquisition_id: uuid.uuid4().hex,
      models.AgentWorkClaim.claimed_at: now,
      models.AgentWorkClaim.updated_at: now,
      models.AgentWorkClaim.revision: next_revision,
      models.AgentWorkClaim.notification_revision: next_revision,
      models.AgentWorkClaim.transfer_notice_revision: None,
    }, synchronize_session=False)
    if changed != 1:
      db.rollback()
      raise ValueError("The released claim changed; inspect it before retrying.")
    # A former owner taking a new acquisition must not receive an old stop
    # notice for the action it now owns. Preserve other recipients' duties.
    stage_retire_obsolete_transfer_notices(db, claim_id=row.id)
    db.commit()
    row = db.get(models.AgentWorkClaim, row.id)
    db.refresh(row)
    return _serialize(db, row, "claimed")
  if row.owner_chat_id == chat_id:
    # Refreshing ownership from a different Goal in the same chat also changes
    # graph edges. Serialize it with follows/transfers and reject reverse edges.
    expected_acquisition = row.acquisition_id
    fence_owner(db, owner_id)
    db.refresh(row)
    if row.owner_chat_id != chat_id or row.acquisition_id != expected_acquisition:
      db.rollback()
      raise ValueError("The claim changed while refreshing; inspect it before retrying.")
    goal_id = _goal_id(db, chat_id, run_id)
    previous_revision = row.revision
    previous_goal_id, previous_run_id = row.owner_goal_id, row.owner_run_id
    changed = db.query(models.AgentWorkClaim).filter(
      models.AgentWorkClaim.id == row.id,
      models.AgentWorkClaim.owner_chat_id == chat_id,
      models.AgentWorkClaim.owner_goal_id == row.owner_goal_id,
      models.AgentWorkClaim.acquisition_id == expected_acquisition,
      models.AgentWorkClaim.revision == previous_revision,
      models.AgentWorkClaim.completed_at.is_(None),
      models.AgentWorkClaim.released_at.is_(None),
    ).update({
      models.AgentWorkClaim.summary: clean_summary,
      models.AgentWorkClaim.owner_run_id: run_id,
      models.AgentWorkClaim.owner_goal_id: goal_id or row.owner_goal_id,
      models.AgentWorkClaim.updated_at: now_naive_utc(),
    }, synchronize_session=False)
    if changed != 1:
      db.rollback()
      raise ValueError("The claim changed while refreshing; inspect it before retrying.")
    db.expire(row)
    db.refresh(row)
    if row.owner_goal_id != previous_goal_id:
      _stage_goal_owner_change(db, row, previous=chat_id,
        previous_run_id=previous_run_id, previous_goal_id=previous_goal_id)
    db.commit()
    db.refresh(row)
    pending_transfer = pending_transfer_notices(db, claim_id=row.id).filter(
      models.AgentWorkClaimRevocation.revision == row.transfer_notice_revision,
    ).first() is not None
    result = _serialize(db, row, "transferred" if pending_transfer else "owned")
    if pending_transfer:
      result["previous_owner_chat_id"] = row.previous_owner_chat_id
    return result
  if reason is None:
    follow_status = _follow(db, row, chat_id=chat_id, run_id=run_id)
    db.commit()
    db.refresh(row)
    result = _serialize(db, row, "held_by_peer")
    result["follow_status"] = follow_status
    if follow_status == "result_owed":
      result["next_action"] = (
        "Do not duplicate this exact action. Your Goal already follows this "
        "acquisition; its result is owed and may be incorporated on its next turn."
      )
    elif follow_status != "followed":
      result["next_action"] = (
        "Do not duplicate this exact action. No new Goal follow was created "
        f"({follow_status}); report the blocker to your coordinator or "
        "reconcile your own work."
      )
    return result
  if expected_owner_chat_id != row.owner_chat_id:
    raise ValueError(
      "The expected owner changed; inspect the current claim before transfer."
    )

  # Transfer may create a reverse Goal edge, so share the tenant-scoped graph
  # fence with ordinary follow registration before checking direct cycles.
  fence_owner(db, owner_id)
  db.expire(row)
  db.refresh(row)
  if row.owner_chat_id != expected_owner_chat_id:
    db.rollback()
    raise ValueError("The expected owner changed; inspect the current claim before transfer.")
  goal_id = _goal_id(db, chat_id, run_id)
  previous = row.owner_chat_id
  previous_run_id = row.owner_run_id
  previous_goal_id = row.owner_goal_id
  previous_revision = row.revision
  now = now_naive_utc()
  # Check the resulting graph in _stage_goal_owner_change under this fence:
  # the former owner's exact edge may already be withdrawn, not restored.
  changed = db.query(models.AgentWorkClaim).filter(
    models.AgentWorkClaim.id == row.id,
    models.AgentWorkClaim.owner_chat_id == expected_owner_chat_id,
    models.AgentWorkClaim.revision == previous_revision,
    models.AgentWorkClaim.completed_at.is_(None),
    models.AgentWorkClaim.released_at.is_(None),
  ).update({
    models.AgentWorkClaim.summary: clean_summary,
    models.AgentWorkClaim.previous_owner_chat_id: previous,
    models.AgentWorkClaim.owner_chat_id: chat_id,
    models.AgentWorkClaim.owner_run_id: run_id,
    models.AgentWorkClaim.owner_goal_id: goal_id,
    models.AgentWorkClaim.takeover_reason: reason,
    models.AgentWorkClaim.updated_at: now,
    models.AgentWorkClaim.revision: previous_revision + 1,
    models.AgentWorkClaim.transfer_notice_revision: previous_revision + 1,
  }, synchronize_session=False)
  if changed != 1:
    db.rollback()
    raise ValueError("The claim changed during transfer; inspect it before retrying.")
  db.expire(row)
  db.refresh(row)
  previous_follow_status = _stage_goal_owner_change(db, row, previous=previous,
    previous_run_id=previous_run_id, previous_goal_id=previous_goal_id)
  _stage_approvals_withdrawn(
    db, previous, key, "the work claim on its action was transferred to another chat",
  )
  stage_retire_obsolete_transfer_notices(db, claim_id=row.id)
  db.add(models.AgentWorkClaimRevocation(
    claim_id=row.id, revision=previous_revision + 1,
    acquisition_id=row.acquisition_id, owner_id=owner_id,
    sender_chat_id=chat_id, recipient_chat_id=previous,
    body=(f"Work claim {key} transferred to {chat_id}: {claim_text(reason, key, 'takeover_reason')} "
          f"(acquisition {row.acquisition_id}, transfer revision {previous_revision + 1})"),
  ))
  # No peer-message helper may commit here. The ownership change and its
  # revocation obligation either both persist or both roll back.
  try:
    db.commit()
  except Exception:
    db.rollback()
    raise
  db.refresh(row)
  result = _serialize(db, row, "transferred")
  # Settlement may have committed between transfer and refresh. The event's
  # recipient, identity and obligation belong to the transfer transaction,
  # not the claim's later state.
  result["transfer_notice_revision"] = previous_revision + 1
  result["notification_pending"] = True
  result["previous_owner_chat_id"] = previous
  result["previous_follow_status"] = previous_follow_status
  # Only this request's newly-created obligation may be delivered inline.
  result["_created_transfer_notice_revision"] = previous_revision + 1
  return result


def _stage_approvals_withdrawn(
  db: Session, chat_id: str | None, work_key: str, reason: str,
) -> None:
  """An approval is open only while its chat holds the claim on its action.

  Every transition that ends this chat's hold (release, completion, a
  peer's transfer) withdraws, in its own transaction, the chat's open
  approvals for the action, reported as the platform's withdrawal: the owner
  is never offered an action this chat no longer holds. Withdrawing an
  approval releases its claim the other way (`owner_input_requests.withdraw`),
  after the row is already closed, so neither direction recurses.
  """
  if chat_id is None:
    return
  from app.owner_input_requests import stage_approvals_withdrawn
  stage_approvals_withdrawn(db, chat_id, {work_key}, reason=reason)


@dataclass(frozen=True)
class ReleasedClaim:
  """One open exact action settled because its owner can no longer act."""

  claim_id: str
  work_key: str
  revision: int
  state: str = "released"
  outcome: str = ""


_DELETED_OWNER_OUTCOME = "Owning chat was deleted before this action completed."
STOPPED_HELPER_OUTCOME = "Owning helper was stopped before this action completed."


def _stage_settle(
  db: Session, row: models.AgentWorkClaim, *, complete: bool, outcome: str,
  work_report: dict | None = None,
) -> ReleasedClaim | None:
  """Settle one still-open claim in the caller's txn, fenced by revision.

  A concurrent explicit finish/transfer wins: the revision fence makes this a
  no-op instead of overwriting an outcome the owner already recorded.
  """
  now = now_naive_utc()
  claim_id, work_key = row.id, row.work_key
  previous_revision = row.revision
  owner_chat_id = row.owner_chat_id
  changed = db.query(models.AgentWorkClaim).filter(
    models.AgentWorkClaim.id == claim_id,
    models.AgentWorkClaim.owner_chat_id == owner_chat_id,
    models.AgentWorkClaim.revision == previous_revision,
    models.AgentWorkClaim.completed_at.is_(None),
    models.AgentWorkClaim.released_at.is_(None),
  ).update({
    models.AgentWorkClaim.outcome: outcome,
    models.AgentWorkClaim.work_report: work_report,
    models.AgentWorkClaim.updated_at: now,
    models.AgentWorkClaim.revision: previous_revision + 1,
    (
      models.AgentWorkClaim.completed_at if complete
      else models.AgentWorkClaim.released_at
    ): now,
  }, synchronize_session=False)
  if changed != 1:
    return None
  stage_stamp_claim_outcome(
    db, row, ("completed" if complete else
              "owner_deleted" if outcome == _DELETED_OWNER_OUTCOME else "released"),
    outcome, work_report=work_report,
  )
  _stage_approvals_withdrawn(
    db, owner_chat_id, work_key,
    f"the work claim on its action was {'completed' if complete else 'released'}: "
    + claim_text(outcome, work_key, "outcome"),
  )
  db.expire(row)
  return ReleasedClaim(
    claim_id=claim_id,
    work_key=work_key,
    revision=previous_revision + 1,
    state="completed" if complete else "released",
    outcome=outcome,
  )


def stage_release_claim(db: Session, row: models.AgentWorkClaim, *, outcome: str) -> bool:
  """Release one open claim in the caller's transaction, fenced by revision;
  False when a concurrent finish or transfer won."""
  return _stage_settle(db, row, complete=False, outcome=outcome) is not None


def _open_claims_for_chat(db: Session, chat_id: str):
  return db.query(models.AgentWorkClaim).filter(
    models.AgentWorkClaim.owner_chat_id == chat_id,
    models.AgentWorkClaim.completed_at.is_(None),
    models.AgentWorkClaim.released_at.is_(None),
  ).all()


def stage_release_claims_for_chat(
  db: Session, chat_id: str, *, outcome: str = _DELETED_OWNER_OUTCOME,
) -> list[ReleasedClaim]:
  """Release a deleted chat's unfinished exact actions in the caller's txn.

  A chat owns its promised Goal, but each workspace claim owns only one shared
  action. Deleting the chat ends both responsibilities: followers may reclaim
  the action, while completed claims remain untouched as idempotency history.
  The caller commits the release atomically with the chat tombstone and then
  nudges exact-Goal dependency delivery. A stopped helper can never act again
  either, so its cancellation releases its claims the same way with its own
  ``outcome``; its chat still exists, so notices addressed to it stay open.
  """
  if outcome == _DELETED_OWNER_OUTCOME:
    _unresolved_transfer_notices(db).filter(
      models.AgentWorkClaimRevocation.recipient_chat_id == chat_id,
    ).update({models.AgentWorkClaimRevocation.outcome: "recipient_deleted",
              models.AgentWorkClaimRevocation.closed_at: now_naive_utc()},
             synchronize_session=False)
  released = [
    settled for row in _open_claims_for_chat(db, chat_id)
    if (settled := _stage_settle(
      db, row, complete=False, outcome=outcome,
    )) is not None
  ]
  db.flush()
  return released


def _goal_outcome(
  status: str, result: str | None, finished: bool,
) -> tuple[bool, str]:
  """Map an ended Goal to (complete, outcome) for one claim it still owns.

  Only a claim the completing Goal names as finished completes. A completed
  claim is terminal for its key, so an unnamed one (declined, deferred, or
  simply not done) is released with the Goal result for followers to judge.
  """
  text = " ".join(str(result or "").split())
  if status == "completed" and finished:
    return True, f"Owning Goal completed: {text}" if text else (
      "Owning Goal completed."
    )
  if status == "completed":
    return False, (
      "Owning Goal completed without recording this action as done"
      + (f": {text}" if text else ".")
    )
  return False, (f"Owning Goal was {status} before this action finished"
                 + (f": {text}" if text else "."))


def stage_settle_goal_claims(
  db: Session, *, chat_id: str, goal_id: str, status: str,
  result: str | None = None, finished_keys: Iterable[str] = (),
  claim_reports: dict[str, dict] | None = None,
) -> list[ReleasedClaim]:
  """Settle one ended Goal's still-open claims in the caller's transaction.

  Called by every lifecycle write that moves a Goal out of ``open`` so the
  claim and the Goal end atomically; a restart can never observe an ended
  Goal that still owns an open exact action. A completing Goal completes only
  the claims it names in ``finished_keys`` and detaches (keeps open, without
  a Goal) the claim of an approval request the chat still asks; every other
  open claim, and every claim of a stopped or dismissed Goal, is released so
  followers may reclaim it (which withdraws an open approval for it,
  `_stage_settle`). A detached claim has no Goal left to settle it, so the
  repair below never releases it; withdrawing the approval does. The caller
  may nudge exact-Goal result delivery after commit; immutable subscribed
  outcomes do not depend on that nudge.
  """
  if not goal_id or status == "open":
    return []
  finished = set(finished_keys)
  settled = []
  # Earlier attempts' unadopted claims stay Goal-less; completion finishes
  # them only when the Goal names them, and never releases them otherwise.
  owned_by_goal = models.AgentWorkClaim.owner_goal_id == goal_id
  named_chat_claim = and_(
    models.AgentWorkClaim.owner_goal_id.is_(None),
    models.AgentWorkClaim.work_key.in_(finished),
  )
  # An approval the chat still asks its owner outlives the Goal that asked
  # it (an offer left at a handoff): completion detaches its claim instead
  # of releasing it, so the owner's later choice still has its action.
  from app.owner_input_requests import open_approval_work_keys
  asked = open_approval_work_keys(db, chat_id) if status == "completed" else set()
  for row in db.query(models.AgentWorkClaim).filter(
    models.AgentWorkClaim.owner_chat_id == chat_id,
    or_(owned_by_goal, named_chat_claim) if finished else owned_by_goal,
    models.AgentWorkClaim.completed_at.is_(None),
    models.AgentWorkClaim.released_at.is_(None),
  ).all():
    if row.work_key in asked and row.work_key not in finished:
      db.query(models.AgentWorkClaim).filter(
        models.AgentWorkClaim.id == row.id,
        models.AgentWorkClaim.revision == row.revision,
        models.AgentWorkClaim.owner_goal_id == goal_id,
        models.AgentWorkClaim.completed_at.is_(None),
        models.AgentWorkClaim.released_at.is_(None),
      ).update({models.AgentWorkClaim.owner_goal_id: None,
                models.AgentWorkClaim.updated_at: now_naive_utc()},
               synchronize_session=False)
      continue
    complete, outcome = _goal_outcome(status, result, row.work_key in finished)
    item = _stage_settle(db, row, complete=complete, outcome=outcome,
                         work_report=(claim_reports or {}).get(row.work_key) if complete else None)
    if item is not None:
      settled.append(item)
  db.flush()
  return settled


def open_claim_keys(
  db: Session, *, chat_id: str, goal_id: str | None = None,
) -> set[str]:
  """Exact actions this chat (or one of its Goals) still owns."""
  query = db.query(models.AgentWorkClaim.work_key).filter(
    models.AgentWorkClaim.owner_chat_id == chat_id,
    models.AgentWorkClaim.completed_at.is_(None),
    models.AgentWorkClaim.released_at.is_(None),
  )
  if goal_id is not None:
    query = query.filter(models.AgentWorkClaim.owner_goal_id == goal_id)
  return {key for (key,) in query.all()}


def contends_open_claim(db: Session, chat_id: str) -> bool:
  """Whether an open claim durably links this chat with another chat.

  The link is the claim's recorded ownership history (a transfer either way)
  or a pending Goal follow either way. A Goal-less collision leaves no record,
  so it links the chats only for the turn that saw it.
  """
  claim = models.AgentWorkClaim
  open_claim = and_(claim.completed_at.is_(None), claim.released_at.is_(None))
  transferred = db.query(claim.id).filter(
    open_claim,
    or_(
      and_(claim.owner_chat_id == chat_id,
           claim.previous_owner_chat_id.is_not(None),
           claim.previous_owner_chat_id != chat_id),
      and_(claim.previous_owner_chat_id == chat_id,
           claim.owner_chat_id.is_not(None),
           claim.owner_chat_id != chat_id),
    ),
  ).exists()
  dependency = models.GoalDependency
  followed = db.query(dependency.id).join(
    claim, claim.id == dependency.target_claim_id,
  ).filter(
    open_claim,
    pending_follow_predicate(),
    dependency.target_kind == "claim_acquisition",
    or_(
      and_(dependency.waiting_chat_id == chat_id,
           claim.owner_chat_id.is_not(None),
           claim.owner_chat_id != chat_id),
      and_(claim.owner_chat_id == chat_id,
           dependency.waiting_chat_id != chat_id),
    ),
  ).exists()
  return bool(db.query(or_(transferred, followed)).scalar())


def completable_claim_keys(db: Session, *, chat_id: str, goal_id: str) -> set[str]:
  """Open keys a completing Goal may name: its own and the chat's Goal-less ones."""
  query = db.query(models.AgentWorkClaim.work_key).filter(
    models.AgentWorkClaim.owner_chat_id == chat_id,
    or_(
      models.AgentWorkClaim.owner_goal_id == goal_id,
      models.AgentWorkClaim.owner_goal_id.is_(None),
    ),
    models.AgentWorkClaim.completed_at.is_(None),
    models.AgentWorkClaim.released_at.is_(None),
  )
  return {key for (key,) in query.all()}


_HELD_KEYS_SHOWN = 10


def held_claims_hint(keys: set[str]) -> str:
  """Name the exact keys an owner holds, for a refusal of a mistyped key.

  Agents settle claims long after taking them and tend to retype a long key
  from memory (a short commit hash, a dropped suffix). Work keys are exact
  identities, so the refusal never guesses a match; it shows the real keys so
  the next call can use one verbatim.
  """
  if not keys:
    return "No open work claims are held here."
  shown = sorted(keys)[:_HELD_KEYS_SHOWN]
  more = len(keys) - len(shown)
  suffix = f" (and {more} more)" if more else ""
  return "Open claims held here: " + ", ".join(shown) + suffix + "."


def stage_settle_claims_with_owner(
  db: Session, chat_id: str,
) -> list[ReleasedClaim]:
  """Idempotent repair: settle claims whose owning Goal or chat has ended.

  Lifecycle writes normally settle claims atomically through
  ``stage_settle_goal_claims``. This re-derives the same result from durable
  Goal state at each post-commit seam, so a Goal ended by any older or
  unforeseen path still cannot strand its claims. Claims taken outside a Goal
  have no Goal lifecycle; they wait for an explicit finish or chat deletion.
  """
  deleted = db.query(models.Chat.deleted_at).filter(
    models.Chat.id == chat_id,
  ).scalar()
  if deleted is not None:
    return stage_release_claims_for_chat(db, chat_id)
  goal_ids = {
    goal_id for (goal_id,) in db.query(models.AgentWorkClaim.owner_goal_id).filter(
      models.AgentWorkClaim.owner_chat_id == chat_id,
      models.AgentWorkClaim.owner_goal_id.is_not(None),
      models.AgentWorkClaim.completed_at.is_(None),
      models.AgentWorkClaim.released_at.is_(None),
    ).all()
  }
  if not goal_ids:
    return []
  settled: list[ReleasedClaim] = []
  for goal in db.query(models.ChatGoal).filter(
    models.ChatGoal.chat_id == chat_id,
    models.ChatGoal.id.in_(goal_ids),
    models.ChatGoal.status != "open",
  ).all():
    settled.extend(stage_settle_goal_claims(
      db, chat_id=chat_id, goal_id=goal.id, status=goal.status,
      result=goal.result,
    ))
  return settled


def finish_work(
  db: Session,
  *,
  owner_id: int,
  chat_id: str,
  work_key: str,
  outcome: str,
  release: bool,
  work_report: dict | None = None,
) -> dict:
  report = WorkReport.model_validate(work_report).model_dump(exclude_none=True) if work_report is not None else None
  key = clean_work_key(work_key)
  clean_outcome = outcome.strip()
  if not clean_outcome:
    raise ValueError("outcome must not be blank")
  row = db.query(models.AgentWorkClaim).filter(
    models.AgentWorkClaim.owner_id == owner_id,
    models.AgentWorkClaim.work_key == key,
  ).first()
  if row is None:
    raise ValueError(
      "No work claim exists for this key. "
      + held_claims_hint(open_claim_keys(db, chat_id=chat_id))
    )
  if row.owner_chat_id != chat_id:
    raise ValueError("Only the current claim owner can finish or release it.")
  if row.released_at is not None and not release:
    # Followers already saw the release and may have reclaimed the action.
    raise ValueError(
      "This claim was already released, so it cannot be recorded as completed: "
      f"{claim_text(row.outcome, row.work_key, 'outcome')} Claim it again "
      "before finishing it."
    )
  if not release and row.completed_at is None and row.released_at is None:
    from app.owner_input_requests import require_approval_answered
    require_approval_answered(db, chat_id, key)
  if (
    row.completed_at is None and row.released_at is None
    and _stage_settle(
      db, row, complete=not release, outcome=clean_outcome, work_report=report,
    ) is None
  ):
    db.rollback()
    raise ValueError("The claim changed while finishing; inspect it before retrying.")
  db.commit()
  db.refresh(row)
  state = "completed" if row.completed_at is not None else "released"
  return _serialize(db, row, state)


def _unresolved_transfer_notices(db: Session):
  return db.query(models.AgentWorkClaimRevocation).filter(
    models.AgentWorkClaimRevocation.outcome.is_(None),
  )


def _deleted_revocation_recipient():
  return ~select(models.Chat.id).where(
    models.Chat.id == models.AgentWorkClaimRevocation.recipient_chat_id,
    models.Chat.deleted_at.is_(None),
  ).exists()


def _superseded_revocation():
  return select(models.AgentWorkClaim.id).where(
    models.AgentWorkClaim.id == models.AgentWorkClaimRevocation.claim_id,
    models.AgentWorkClaim.owner_chat_id == models.AgentWorkClaimRevocation.recipient_chat_id,
    models.AgentWorkClaim.revision > models.AgentWorkClaimRevocation.revision,
    models.AgentWorkClaim.completed_at.is_(None),
    models.AgentWorkClaim.released_at.is_(None),
  ).exists()


def stage_retire_obsolete_transfer_notices(db: Session, *, claim_id: str | None = None):
  """Keep obsolete obligations as history, without pretending delivery occurred."""
  query = _unresolved_transfer_notices(db)
  if claim_id is not None:
    query = query.filter(models.AgentWorkClaimRevocation.claim_id == claim_id)
  query.filter(_deleted_revocation_recipient()).update(
    {models.AgentWorkClaimRevocation.outcome: "recipient_deleted",
     models.AgentWorkClaimRevocation.closed_at: now_naive_utc()}, synchronize_session=False,
  )
  query.filter(_superseded_revocation()).update(
    {models.AgentWorkClaimRevocation.outcome: "superseded",
     models.AgentWorkClaimRevocation.closed_at: now_naive_utc()}, synchronize_session=False,
  )


def pending_transfer_notices(db: Session, *, claim_id: str | None = None):
  # Projection stays truthful before the sweep repairs older lifecycle paths.
  query = _unresolved_transfer_notices(db).filter(
    ~_deleted_revocation_recipient(), ~_superseded_revocation(),
  )
  if claim_id is not None:
    query = query.filter(models.AgentWorkClaimRevocation.claim_id == claim_id)
  return query.order_by(models.AgentWorkClaimRevocation.created_at,
                        models.AgentWorkClaimRevocation.revision)


def acknowledge_transfer_notice(
  db: Session, *, claim_id: str, revision: int,
) -> None:
  """Acknowledge only this obligation, never a later transfer's notice.

  This is a delivery-path receipt, not evidence the former executor stopped.
  """
  changed = db.query(models.AgentWorkClaimRevocation).filter_by(
    claim_id=claim_id, revision=revision, outcome=None,
  ).update({models.AgentWorkClaimRevocation.closed_at: now_naive_utc(),
            models.AgentWorkClaimRevocation.outcome: "delivered"},
           synchronize_session=False)
  # Retain the last-transfer projection for existing claim readers. Recovery
  # and notification_pending use per-transfer obligations, never this latch.
  if changed:
    db.query(models.AgentWorkClaim).filter(
      models.AgentWorkClaim.id == claim_id,
      models.AgentWorkClaim.transfer_notice_revision == revision,
      models.AgentWorkClaim.notification_revision < revision,
    ).update({models.AgentWorkClaim.notification_revision: revision},
             synchronize_session=False)
  db.commit()
