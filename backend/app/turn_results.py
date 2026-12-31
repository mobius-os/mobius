"""Which reply took a finished wait's or dependency's result.

The writer records what each turn carries at provider entry
(``ChatRun.admitted_*_results_json``), before that turn has written a word. The
line that tells the owner what started a reply belongs to it from then on: it
leads the first reply that carried the result and never moves, whether that
turn succeeds, fails or is retried by a later one.
"""

from collections.abc import Iterable

from sqlalchemy import Text, cast, or_
from sqlalchemy.orm import Session

from app import models

_ADMITTED = {
  "wait": models.ChatRun.admitted_wait_results_json,
  "dependency": models.ChatRun.admitted_dependency_results_json,
}


def carrying_runs(db: Session, chat_id: str, kind: str) -> dict[str, list[tuple[str, bool]]]:
  """Each result's turns, oldest first, as (run id, is it running)."""
  admitted = _ADMITTED[kind]
  runs: dict[str, list[tuple[str, bool]]] = {}
  for run_id, status, ids in db.query(
    models.ChatRun.id, models.ChatRun.status, admitted,
  ).filter(
    models.ChatRun.chat_id == chat_id, admitted.is_not(None),
    cast(admitted, Text).not_in(("null", "[]")),
  ).order_by(models.ChatRun.started_at, models.ChatRun.id):
    for result_id in ids or ():
      runs.setdefault(result_id, []).append((run_id, status == "running"))
  return runs


def first_reply(runs: Iterable[str | None], answer_by_run_id: dict[str, int]) -> int | None:
  """The first of these runs whose reply is in the transcript."""
  return next((answer_by_run_id[run] for run in runs if run in answer_by_run_id), None)


def replied_runs(db: Session, chat_id: str) -> set[str]:
  """The runs that have a visible reply in this chat."""
  from app.goal_plans import assistant_message_run_id
  from app.transcript_rows import metadata
  return {
    run_id for message in metadata(db, db.get(models.Chat, chat_id))
    if message.get("role") == "assistant" and not message.get("hidden")
    and (run_id := assistant_message_run_id(message.get("id"))) is not None
  }


def running_turn_results(db: Session, chat_id: str, run_id: str | None) -> dict | None:
  """What the running turn carries, before its reply has a row of its own.

  ``carried`` names every result this turn is following up (no longer owed
  above the composer); ``wait_summaries`` are the lines that lead its reply,
  as the transcript will show them.
  """
  run = db.get(models.ChatRun, run_id) if run_id else None
  if run is None or run.chat_id != chat_id or run.status != "running":
    return None
  from app.chat_waits import activation_wait_id, wait_summary
  waits = list(run.admitted_wait_results_json or ())
  if (activated := activation_wait_id(run_id)) and (row := db.get(models.ChatWait, activated)) \
      and row.chat_id == chat_id and row.status in ("met", "expired", "failed"):
    waits.append(row.id)
  dependencies = [
    row.id for row in db.query(models.GoalDependency).filter(
      models.GoalDependency.id.in_(run.admitted_dependency_results_json or ()),
      # A result the turn's own call returned did not start it.
      or_(models.GoalDependency.created_by_run_id.is_(None),
          models.GoalDependency.created_by_run_id != run_id),
    )
  ] if run.admitted_dependency_results_json else []
  if not waits and not dependencies:
    return None

  def led(kind, model, ids):
    """Those no earlier turn's reply already shows (it may have left none)."""
    if not ids:
      return []
    runs = carrying_runs(db, chat_id, kind)
    earlier = {item: [run for run, _ in runs.get(item, []) if run != run_id] for item in ids}
    replies = replied_runs(db, chat_id) if any(earlier.values()) else set()
    return db.query(model).filter(
      model.id.in_([item for item in ids if not replies.intersection(earlier[item])]),
    ).order_by(model.created_at, model.id).all()

  from app.goal_dependencies import dependency_summary
  wait_rows = led("wait", models.ChatWait, waits)
  dependency_rows = led("dependency", models.GoalDependency, dependencies)
  return {
    "run_id": run_id,
    "carried": [*waits, *dependencies],
    "wait_summaries": [
      *(wait_summary(row, woke_answer=True, pending=False) for row in wait_rows),
      *({**dependency_summary(db, row), "woke_answer": True, "delivery_pending": False}
        for row in dependency_rows),
    ],
  }
