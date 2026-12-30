"""Canonical read-side queries for durable chat-run state.

``ChatRun`` is the sole durable source of truth for whether work is running,
parked, or awaiting continuation. Runtime ownership still lives in
``runner_registry`` and the writer actor, but persisted state must never be
reconstructed from a second per-chat marker.
"""

from collections.abc import Iterable, Mapping
from typing import Any
import uuid

from sqlalchemy.orm import Session

from app import models
from app.goal_commands import (
  goal_objective,
  is_goal_continue,
  is_natural_goal_resume,
)


def open_goal_identity_for_chat(
  db: Session, chat_id: str, goal_id: str | None,
) -> tuple[str | None, str | None]:
  """Bind a run only to an open Goal owned by that run's chat."""
  goal = db.get(models.ChatGoal, goal_id) if goal_id else None
  if goal is None or goal.chat_id != chat_id or goal.status != "open":
    return None, None
  return goal.objective, goal.id


def _recoverable_result_goal(
  db: Session,
  chat_id: str,
  source: models.ChatRun | None,
) -> tuple[str | None, str | None]:
  """A delivery names its Goal; only the Goal's explicit outcome can retire it."""
  if source is None or not source.goal_id:
    return None, None
  return open_goal_identity_for_chat(db, chat_id, source.goal_id)


def _wait_result_row(db, chat_id, message):
  """Resolve a saved notice to immutable ownership, never the run's new Goal."""
  from app.continuations import PLATFORM_ACTIVATION_RESULT_MESSAGE_KIND
  prefix = ("activation-result-" if message.get("kind") == PLATFORM_ACTIVATION_RESULT_MESSAGE_KIND
            else "wait-result-")
  cid = message.get("cid")
  if not isinstance(cid, str) or not cid.startswith(prefix):
    return None
  wait_id = cid.removeprefix(prefix).removesuffix(".retry")
  return db.query(models.ChatWait).filter(
    models.ChatWait.id == wait_id, models.ChatWait.chat_id == chat_id,
    models.ChatWait.created_by_run_id == message.get("source_work_id"),
  ).first()


def goal_identity_for_run_start(db, chat_id, message):
  """Resolve explicit intent and exact delivery identity, never attempt outcome."""
  from app.continuations import (
    continuation_reason, is_continuation_message,
    DELEGATION_RESULT_MESSAGE_KIND, PEER_MESSAGE_WAKE_KIND,
    PLATFORM_ACTIVATION_RESULT_MESSAGE_KIND, WAIT_RESULT_MESSAGE_KIND,
    DEPENDENCY_RESULT_MESSAGE_KIND,
  )
  message = message or {}
  # Only the owner's own words are commands; a guest's row never is.
  from app.chat_authors import command_text
  content = command_text(message)
  objective = goal_objective(content)
  if objective is not None:
    return objective, uuid.uuid4().hex
  reason = continuation_reason(message)
  kind = message.get("kind")
  if is_continuation_message(message) and "goal_id" in message:
    goal = db.get(models.ChatGoal, message["goal_id"]) if message["goal_id"] else None
    allowed = {"open", "stopped"} if reason == "manual" else {"open"}
    if goal is not None and goal.chat_id == chat_id and goal.status in allowed:
      return goal.objective, goal.id
    return None, None
  exact_goal_id = None
  if kind == DELEGATION_RESULT_MESSAGE_KIND:
    exact_goal_id = message.get("source_work_id")
  elif kind in {WAIT_RESULT_MESSAGE_KIND, PLATFORM_ACTIVATION_RESULT_MESSAGE_KIND}:
    wait = _wait_result_row(db, chat_id, message)
    goal = db.get(models.ChatGoal, wait.goal_id) if wait is not None and wait.goal_id else None
    if goal is not None and goal.chat_id == chat_id and goal.status == "open":
      return goal.objective, goal.id
    return None, None
  elif kind == DEPENDENCY_RESULT_MESSAGE_KIND:
    from app.goal_dependencies import dependency_result_row
    row = dependency_result_row(db, chat_id, message)
    return open_goal_identity_for_chat(db, chat_id, row.waiting_goal_id if row is not None else None)
  elif kind == PEER_MESSAGE_WAKE_KIND:
    # New peer carriers retain the exact Goal, including an explicit NULL.
    # Uncorrelated old carriers cannot prove ownership after source rebinding.
    goal_id = message.get("goal_id")
    return open_goal_identity_for_chat(db, chat_id, goal_id)
  if exact_goal_id:
    goal = db.get(models.ChatGoal, exact_goal_id)
    if goal is not None and goal.chat_id == chat_id and goal.status == "open":
      return goal.objective, goal.id
    return None, None
  if kind == DELEGATION_RESULT_MESSAGE_KIND:
    return None, None

  manual = reason == "manual"
  natural = not kind and is_natural_goal_resume(content)
  literal = is_goal_continue(content)
  semantic = is_continuation_message(message)
  if not (manual or natural or literal or semantic):
    return None, None
  if natural:
    pending_question = db.query(models.Chat.pending_question_id).filter(
      models.Chat.id == chat_id,
    ).scalar()
    waiting = db.query(models.ChatWait.id).filter(
      models.ChatWait.chat_id == chat_id, models.ChatWait.status == "armed",
    ).first()
    if pending_question or waiting:
      return None, None
  if semantic and not (manual or literal):
    previous = latest_run(db, chat_id)
    if previous is not None and previous.goal_id:
      return _recoverable_result_goal(db, chat_id, previous)
    # A recovery may have an intervening goal-less failed attempt. The latest
    # durable work record still owns intent; there is no run-history search.

  goal = db.query(models.ChatGoal).filter(
    models.ChatGoal.chat_id == chat_id,
  ).order_by(models.ChatGoal.created_at.desc(), models.ChatGoal.id.desc()).first()
  if goal is None or goal.status not in ({"open", "stopped"} if manual or literal and not semantic else {"open"}):
    return None, None
  return goal.objective, goal.id


def queued_continuation_root(
  db: Session,
  chat_id: str,
  message: Mapping[str, Any] | None,
) -> str | None:
  """Resolve queued results and saved answers to their exact originating work."""
  if not isinstance(message, Mapping):
    return None
  from app.continuations import (
    DELEGATION_RESULT_MESSAGE_KIND,
    WAIT_RESULT_MESSAGE_KIND, DEPENDENCY_RESULT_MESSAGE_KIND,
    helper_answer_question_id,
    product_result_run_token,
  )
  from app.owner_input import QUESTION_CLOSED_REASON

  if message.get("kind") == DEPENDENCY_RESULT_MESSAGE_KIND:
    from app.goal_dependencies import dependency_result_row
    row = dependency_result_row(db, chat_id, message)
    source = db.get(models.ChatRun, row.created_by_run_id) if row is not None and row.created_by_run_id else None
    if source is not None and source.chat_id == chat_id:
      return source.root_run_id or source.id
    return product_result_run_token(chat_id, message)

  if message.get("kind") == WAIT_RESULT_MESSAGE_KIND:
    wait = _wait_result_row(db, chat_id, message)
    if wait is not None and wait.root_run_id:
      root = db.query(models.ChatRun.id).filter(
        models.ChatRun.id == wait.root_run_id, models.ChatRun.chat_id == chat_id,
      ).first()
      return wait.root_run_id if root is not None else None
    return product_result_run_token(chat_id, message)

  question_id = helper_answer_question_id(message)
  if question_id is not None:
    # A parent's queued answer resumes exactly its question's asking root.
    root_run_id = db.query(models.DelegationQuestion.root_run_id).filter(
      models.DelegationQuestion.id == question_id,
      models.DelegationQuestion.child_chat_id == chat_id,
    ).scalar()
    if root_run_id is None or db.query(models.ChatRun.id).filter(
      models.ChatRun.chat_id == chat_id, models.ChatRun.id == root_run_id,
    ).first() is None:
      return None
    return root_run_id
  kind = message.get("kind")
  source_work_id = message.get("source_work_id")
  physical_result_id = product_result_run_token(chat_id, message)
  if not isinstance(source_work_id, str) or not source_work_id:
    return physical_result_id if kind == WAIT_RESULT_MESSAGE_KIND else None
  query = db.query(models.ChatRun).filter(models.ChatRun.chat_id == chat_id)
  if kind == WAIT_RESULT_MESSAGE_KIND or (
    kind == "continuation" and message.get("continuation_reason") in {"question_answer", QUESTION_CLOSED_REASON}
  ):
    source = query.filter(models.ChatRun.id == source_work_id).first()
  elif kind == DELEGATION_RESULT_MESSAGE_KIND:
    return helper_result_continuation_root(db, chat_id, source_work_id)
  else:
    return None
  if source is None:
    return physical_result_id if kind == WAIT_RESULT_MESSAGE_KIND else None
  root_run_id = source.root_run_id or source.id
  exists = db.query(models.ChatRun.id).filter(
    models.ChatRun.chat_id == chat_id,
    models.ChatRun.id == root_run_id,
  ).first()
  return root_run_id if exists is not None else None


def helper_result_continuation_root(
  db: Session, chat_id: str, source_work_id: str,
) -> str | None:
  """A Goal's helpers resume its latest attempt, not their spawning attempt."""
  query = db.query(models.ChatRun).filter(models.ChatRun.chat_id == chat_id)
  goal = db.query(models.ChatGoal).filter(
    models.ChatGoal.id == source_work_id,
    models.ChatGoal.chat_id == chat_id,
  ).first()
  source = None
  if goal is not None:
    source = query.filter(models.ChatRun.goal_id == goal.id).order_by(
      models.ChatRun.started_at.desc(), models.ChatRun.id.desc(),
    ).first()
    if source is None and goal.completion_run_id:
      source = query.filter(models.ChatRun.id == goal.completion_run_id).first()
  if source is None:
    # Plain work names its own physical root.
    source = query.filter(models.ChatRun.id == source_work_id).first()
  if source is None:
    # Nested helpers inherit an ancestor Goal without a ChatGoal in this chat.
    # Resolve the newest spawning attempt, not the first helper inserted for
    # this source. Multiple helpers may share an attempt.
    source = query.join(
      models.Delegation,
      models.Delegation.parent_root_run_id == models.ChatRun.id,
    ).filter(
      models.Delegation.parent_chat_id == chat_id,
      (models.Delegation.goal_id == source_work_id) |
      ((models.Delegation.goal_id.is_(None)) &
       (models.Delegation.parent_root_run_id == source_work_id)),
    ).order_by(
      models.ChatRun.started_at.desc(), models.ChatRun.id.desc(),
    ).first()
  if source is None:
    return None
  root = source.root_run_id or source.id
  return root if query.filter(models.ChatRun.id == root).first() is not None else None


def latest_run(db: Session, chat_id: str) -> models.ChatRun | None:
  """Return the deterministic latest durable run for one chat."""
  return (
    db.query(models.ChatRun)
    .filter(models.ChatRun.chat_id == chat_id)
    .order_by(
      models.ChatRun.started_at.desc(),
      models.ChatRun.id.desc(),
    )
    .first()
  )


def run_is_latest(db: Session, run: models.ChatRun) -> bool:
  """Whether ``run`` is the deterministic latest run for its chat."""
  latest = latest_run(db, run.chat_id)
  return latest is not None and latest.id == run.id


def has_run_in(
  db: Session,
  chat_id: str,
  statuses: Iterable[str],
) -> bool:
  """Whether a chat has any durable run in one of ``statuses``."""
  wanted = tuple(statuses)
  if not wanted:
    return False
  return db.query(models.ChatRun.id).filter(
    models.ChatRun.chat_id == chat_id,
    models.ChatRun.status.in_(wanted),
  ).first() is not None


def has_running_run(db: Session, chat_id: str) -> bool:
  return has_run_in(db, chat_id, ("running",))


def has_nonterminal_run(db: Session, chat_id: str) -> bool:
  return has_run_in(db, chat_id, models.NONTERMINAL_RUN_STATUSES)


def running_run(db: Session, chat_id: str) -> models.ChatRun | None:
  """Return the latest currently-running row for one chat."""
  return (
    db.query(models.ChatRun)
    .filter(
      models.ChatRun.chat_id == chat_id,
      models.ChatRun.status == "running",
    )
    .order_by(
      models.ChatRun.started_at.desc(),
      models.ChatRun.id.desc(),
    )
    .first()
  )


def running_goal_objective(db: Session, chat_id: str) -> str | None:
  """Return the live or latest still-unsettled Goal label for UI reads."""
  from app.goal_plans import active_goal_rows

  rows = active_goal_rows(db, chat_id)
  return rows[0].goal_objective if rows is not None else None


def latest_provider_goal_is_dismissed(db: Session, chat_id: str) -> bool:
  """Whether the newest provider-backed Goal is hidden by direct clearing."""
  dismissed_goal_id = db.query(models.Chat.dismissed_goal_id).filter(
    models.Chat.id == chat_id,
  ).scalar()
  if not dismissed_goal_id:
    return False
  latest_goal_row = (
    db.query(models.ChatRun.goal_id)
    .filter(
      models.ChatRun.chat_id == chat_id,
      models.ChatRun.goal_id.isnot(None),
    )
    .order_by(models.ChatRun.started_at.desc(), models.ChatRun.id.desc())
    .first()
  )
  latest_goal_id = latest_goal_row[0] if latest_goal_row is not None else None
  return latest_goal_id == dismissed_goal_id


def running_chat_ids(
  db: Session,
  chat_ids: Iterable[str] | None = None,
) -> set[str]:
  """Return chat ids with a durable running row, optionally bounded."""
  query = db.query(models.ChatRun.chat_id).filter(
    models.ChatRun.status == "running",
  )
  if chat_ids is not None:
    bounded = tuple(dict.fromkeys(chat_ids))
    if not bounded:
      return set()
    query = query.filter(models.ChatRun.chat_id.in_(bounded))
  return {str(row[0]) for row in query.distinct().all()}
