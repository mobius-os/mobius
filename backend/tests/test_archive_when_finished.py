"""A chat whose job succeeded is archived only once it has fully finished.

Updates and Goals succeed mid-turn. The chat then still reports the result and
may ask the owner something, so it stays in Recents until the owner answered
and the work that followed ended.
"""
import uuid
from datetime import timedelta

import pytest

from app import chat_archive, models
from app.timeutil import now_naive_utc


@pytest.fixture
def marked_chat(db, chat):
  chat_archive.stage_file_when_finished(chat)
  db.commit()
  return chat


def _run(db, chat, status="completed", *, ended_at=None):
  run = models.ChatRun(
    id=str(uuid.uuid4()), chat_id=chat.id, provider="claude", status=status,
    started_at=now_naive_utc(),
    ended_at=None if status == "running" else ended_at or now_naive_utc(),
  )
  db.add(run)
  db.commit()
  return run


def _ask(db, chat):
  request = models.OwnerInputRequest(
    id=str(uuid.uuid4()), chat_id=chat.id, key="followups",
    spec_json={"prompt": "Add the new features?"}, shown_revision=1,
  )
  db.add(request)
  db.commit()
  return request


def _sweep_archives(db, chat):
  filed = chat_archive.archive_finished_chats(db)
  db.expire_all()
  assert (db.get(models.Chat, chat.id).archived_at is not None) == (chat.id in filed)
  return chat.id in filed


def test_a_finished_chat_is_archived_unpinned_and_unmarked(db, marked_chat):
  marked_chat.pinned_at = now_naive_utc()
  _run(db, marked_chat)

  assert _sweep_archives(db, marked_chat)
  assert marked_chat.pinned_at is None
  assert not chat_archive.is_marked(marked_chat)


def test_an_open_question_keeps_the_chat_in_recents_until_the_answer_is_worked_through(
  db, marked_chat,
):
  first = _run(db, marked_chat)
  question = _ask(db, marked_chat)
  assert not _sweep_archives(db, marked_chat)

  # "Not now" hides the question without answering it.
  question.muted_revision = question.revision
  db.commit()
  assert not _sweep_archives(db, marked_chat)

  question.status = "answered"
  question.answered_at = first.ended_at + timedelta(seconds=1)
  db.commit()
  assert not _sweep_archives(db, marked_chat), "the answer has not had its turn yet"

  followup = _run(db, marked_chat, "running")
  assert not _sweep_archives(db, marked_chat)

  followup.status = "completed"
  followup.ended_at = question.answered_at + timedelta(seconds=1)
  db.commit()
  assert _sweep_archives(db, marked_chat)


@pytest.mark.parametrize("status", ["running", "parked", "failed", "stopped", "interrupted"])
def test_a_turn_that_did_not_complete_keeps_the_chat_in_recents(db, marked_chat, status):
  _run(db, marked_chat, status)
  assert not _sweep_archives(db, marked_chat)


def test_queued_messages_waits_and_unsettled_goals_keep_the_chat_in_recents(db, marked_chat):
  _run(db, marked_chat)
  marked_chat.pending_messages = [{"role": "user", "content": "One more thing"}]
  db.commit()
  assert not _sweep_archives(db, marked_chat)
  marked_chat.pending_messages = []

  wait = models.ChatWait(
    id=str(uuid.uuid4()), chat_id=marked_chat.id, kind="timer",
    description="Checks finish", status="armed",
    next_check_at=now_naive_utc() + timedelta(hours=1),
    deadline_at=now_naive_utc() + timedelta(hours=1),
  )
  db.add(wait)
  db.commit()
  assert not _sweep_archives(db, marked_chat)
  db.delete(wait)

  goal = models.ChatGoal(id=str(uuid.uuid4()), chat_id=marked_chat.id, objective="Update")
  db.add(goal)
  for unsettled in ("open", "stopped"):
    goal.status = unsettled
    db.commit()
    assert not _sweep_archives(db, marked_chat)
  goal.status = "completed"
  db.commit()
  assert _sweep_archives(db, marked_chat)


def test_an_ordinary_finished_chat_is_never_archived(db, chat):
  _run(db, chat)
  assert not _sweep_archives(db, chat)


def test_archiving_by_hand_consumes_the_mark_so_a_restored_chat_stays(db, marked_chat):
  _run(db, marked_chat)
  chat_archive.archive_chat(db, marked_chat)
  chat_archive.unarchive_chat(db, marked_chat)
  assert not _sweep_archives(db, marked_chat)
