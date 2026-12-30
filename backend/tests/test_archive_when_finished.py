"""A chat whose job succeeded is archived only once it has fully finished.

Updates and Goals succeed mid-turn. The chat then still reports the result and
may ask the owner something, so it stays in Recents until the owner answered
and the work that followed ended.
"""
import asyncio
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
  filed = asyncio.run(chat_archive.archive_finished_chats())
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


# ── The owner takes a marked chat back into use ────────────────────────────


def _post(client, auth, chat, monkeypatch, body, *, running):
  from app import chat as chat_mod
  from app.routes import chats_stream

  async def no_run(*args, **kwargs):
    return None

  monkeypatch.setattr(chats_stream, "run_chat", no_run)
  monkeypatch.setattr(
    chats_stream, "_schedule_continuation",
    lambda **kwargs: chat_mod.discard_starting(kwargs["chat_id"]),
  )
  if running:
    monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  response = client.post(f"/api/chats/{chat.id}/messages", json=body, headers=auth)
  assert response.status_code == 202, response.text


def _still_marked(db, chat):
  db.expire_all()
  return chat_archive.is_marked(db.get(models.Chat, chat.id))


@pytest.mark.parametrize("running", [False, True], ids=["new-turn", "queued"])
def test_a_message_the_owner_types_keeps_the_chat(
  client, auth, db, marked_chat, monkeypatch, running,
):
  marked_chat.agent_settings_json = {**marked_chat.agent_settings_json, "effort": "high"}
  db.commit()

  _post(client, auth, marked_chat, monkeypatch, {"content": "One more thing"}, running=running)

  assert not _still_marked(db, marked_chat)
  assert db.get(models.Chat, marked_chat.id).agent_settings_json["effort"] == "high"


def test_pinning_keeps_the_chat(client, auth, db, marked_chat):
  _run(db, marked_chat)

  response = client.patch(
    f"/api/chats/{marked_chat.id}", json={"pinned": True}, headers=auth,
  )

  assert response.status_code == 200, response.text
  assert not _still_marked(db, marked_chat)
  assert not _sweep_archives(db, marked_chat)
  assert marked_chat.pinned_at is not None


def test_unpinning_and_renaming_leave_the_mark(client, auth, db, marked_chat):
  for change in ({"pinned": False}, {"title": "Updated Notes"}):
    response = client.patch(f"/api/chats/{marked_chat.id}", json=change, headers=auth)
    assert response.status_code == 200, response.text
  assert _still_marked(db, marked_chat)


def test_answering_the_chats_question_still_lets_it_finish(
  client, auth, db, marked_chat, monkeypatch,
):
  from tests.test_chats_stream_answer_race import _seed_question_block

  _seed_question_block(marked_chat.id, "q-marked")
  db.expire_all()
  db.get(models.Chat, marked_chat.id).pending_question_id = "q-marked"
  db.commit()

  _post(client, auth, marked_chat, monkeypatch, {
    "content": "- Pick one: b", "hidden": True,
    "answers": {"Pick one": "b"}, "question_id": "q-marked",
  }, running=False)

  assert _still_marked(db, marked_chat)


def test_answering_an_open_request_still_lets_it_finish(
  client, auth, db, marked_chat, monkeypatch,
):
  from app import owner_input_requests as requests
  from app.routes import chats_stream
  from tests import owner_input_fixtures as inputs

  _run(db, marked_chat)
  requests.record_request(
    db, chat_id=marked_chat.id, run_id=None, goal_id=None, key="followups",
    spec={"prompt": "Add the new features?"},
  )
  db.query(models.OwnerInputRequest).update({"shown_revision": 1})
  db.commit()

  async def not_started(*args, **kwargs):
    return None

  monkeypatch.setattr(chats_stream, "start_queued_owner_continuation", not_started)
  response = inputs.answer(
    client, auth, marked_chat.id, inputs.item("followups", text="Yes, add them"),
  )

  assert response.status_code == 202, response.text
  assert _still_marked(db, marked_chat)


def test_a_turn_that_starts_after_the_search_keeps_the_chat_in_recents(db, marked_chat, monkeypatch):
  """The search runs in a worker, so its answer can be old: the check that
  decides runs again on the event loop, where no turn can start before the save."""
  _run(db, marked_chat)
  search = chat_archive._marked_chat_ids

  def a_turn_starts_meanwhile():
    found = search()
    _run(db, marked_chat, "running")
    return found

  monkeypatch.setattr(chat_archive, "_marked_chat_ids", a_turn_starts_meanwhile)
  assert not _sweep_archives(db, marked_chat)
