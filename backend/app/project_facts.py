"""Facts agents save for a project, until they are filed into its notes.

Saving is one short call (the ``remember_for_project`` tool), so it asks as
little as possible of whatever model a chat runs on; turning facts into linked
notes is ``project_filing``'s, with the owner's background model. This is how
the Memory app divides the work for the owner's own memory.

Agents see a saved fact from the next message in any of the project's chats
(``project_knowledge.agent_block``), filed or not. One that filing left out of
the notes stays a while with the reason, for the project's owner to check.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta

from sqlalchemy.orm import Session

from app import models
from app.chat_log_redaction import scrub_secrets
from app.timeutil import now_naive_utc

FACT_MAX_CHARS = 2_000
# Far more than a day's work saves; past it, something saves in a loop.
WAITING_MAX = 300
LEFT_OUT_KEPT = timedelta(days=30)


class CannotSave(Exception):
  """Why a fact was not saved, in words for the agent."""


def save(db: Session, project_id: str, chat_id: str, text: str) -> str:
  """Save the fact and return it as saved: everyone on the project reads it and
  a Git push includes the notes, so what looks like a key is taken out."""
  fact = scrub_secrets(text).strip()
  if not fact:
    raise CannotSave("Say the fact to remember.")
  if len(fact) > FACT_MAX_CHARS:
    raise CannotSave(f"Save one fact of at most {FACT_MAX_CHARS} characters; split this up.")
  held = waiting(db, project_id)
  if any(row.text == fact for row in held):
    return fact
  if len(held) >= WAITING_MAX:
    raise CannotSave("Too many facts are waiting to be filed. Do not save more now.")
  db.add(models.ProjectFact(project_id=project_id, chat_id=chat_id, text=fact))
  db.commit()
  return fact


def waiting(db: Session, project_id: str, member: models.ProjectMember | None = None) -> list[models.ProjectFact]:
  """The project's facts not filed yet, oldest first; for a ``member``, those
  saved since they joined. An earlier one may be private, and it reaches them
  once filing, which leaves such facts out, has put it in a note."""
  return db.query(models.ProjectFact).filter(
    models.ProjectFact.project_id == project_id,
    *([models.ProjectFact.saved_at >= member.joined_at] if member is not None else []),
  ).order_by(models.ProjectFact.id).all()


def remove(db: Session, project_id: str, fact_id: int) -> bool:
  """Take back a fact before it is filed; whether it was still waiting."""
  row = models.ProjectFact
  gone = db.query(row).filter(row.project_id == project_id, row.id == fact_id).delete()
  db.commit()
  return bool(gone)


def put_last(db: Session, fact_ids: Iterable[int]) -> None:
  """Have these facts wait behind the others, in the caller's transaction."""
  for row in db.query(models.ProjectFact).filter(models.ProjectFact.id.in_(fact_ids)).all():
    db.add(models.ProjectFact(
      project_id=row.project_id, chat_id=row.chat_id, text=row.text, saved_at=row.saved_at,
    ))
    db.flush()  # Given its new place before the old one can be used again.
    db.delete(row)


def keep_left_out(db: Session, project_id: str, facts: Iterable[tuple[str, str]]) -> None:
  """Keep the facts (each with why) that filing put in no note, in the
  caller's transaction, and drop those shown long enough."""
  row, now = models.ProjectLeftOutFact, now_naive_utc()
  db.query(row).filter(
    row.project_id == project_id, row.left_out_at < now - LEFT_OUT_KEPT,
  ).delete(synchronize_session=False)
  db.add_all(row(project_id=project_id, text=text, why=why, left_out_at=now) for text, why in facts)


def left_out(db: Session, project_id: str) -> list[models.ProjectLeftOutFact]:
  """The project's facts recently left out of its notes, newest first."""
  row = models.ProjectLeftOutFact
  return db.query(row).filter(
    row.project_id == project_id, row.left_out_at >= now_naive_utc() - LEFT_OUT_KEPT,
  ).order_by(row.id.desc()).all()
