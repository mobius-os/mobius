"""Chat entry keeps large transcript and historical-plan reads demand driven."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.orm import load_only

from app import goal_plans, models
from tests.goal_fixtures import persist_goal_fixture
from app.chat_writer import ReplaceTranscript, get_writer
from app.database import SessionLocal, engine


@contextmanager
def _selects():
  statements = []

  def capture(_conn, _cursor, statement, _parameters, _context, _many):
    if statement.lstrip().upper().startswith("SELECT"):
      statements.append(" ".join(statement.lower().split()).split(" from ", 1)[0])

  event.listen(engine, "before_cursor_execute", capture)
  try:
    yield statements
  finally:
    event.remove(engine, "before_cursor_execute", capture)


def _transcript_reads(statements):
  return [sql for sql in statements if "chat_messages.body" in sql]


def _new_chat(client, auth, messages=None):
  response = client.post("/api/chats", headers=auth, json={
    "title": "Read cost regression", "messages": messages or [],
  })
  assert response.status_code == 200, response.text
  return response.json()["id"]


def _run(
  db, chat_id, *, run_id="root", goal_id="goal", status="completed",
  start=0, end=5, root_id=None, task_status=None,
):
  base = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
  run = models.ChatRun(
    id=run_id, root_run_id=root_id or run_id, chat_id=chat_id,
    goal_id=goal_id, goal_objective="Preserve every answer", provider="codex",
    status=status, started_at=base + timedelta(seconds=start),
    ended_at=base + timedelta(seconds=end),
  )
  plan = None
  if task_status:
    plan = {"version": 1, "tasks": [{
      "id": "verify", "title": "Verify", "status": task_status,
      "depends_on": [],
    }]}
  db.add(run)
  persist_goal_fixture(db, run, status=(
    "completed" if status == "completed" and task_status in (None, "completed", "cancelled") else "open"
  ), plan=plan, revision=1 if plan is not None else 0)
  db.commit()
  return run


def test_cold_goal_runtime_without_question_never_reads_transcript(
  client, auth, db,
):
  chat_id = _new_chat(client, auth)
  _run(db, chat_id, status="running")
  with _selects() as statements:
    response = client.get(f"/api/chats/{chat_id}/runtime", headers=auth)
  assert response.status_code == 200, response.text
  assert not _transcript_reads(statements)
  assert not any("chats.live_assistant" in sql for sql in statements)


@pytest.mark.parametrize("start,end,expected", [
  (0, 2, False), (3, 3, False), (0, 3, False),
  (3, 4, True), (0, None, True),
])
def test_resumed_goal_only_hydrates_plan_at_final_anchor(
  client, auth, db, monkeypatch, start, end, expected,
):
  messages = [
    {"role": "user", "content": "start"},
    {"role": "assistant", "content": "first", "ts": 1787486401000},
    {"role": "user", "content": "continue"},
    {"role": "assistant", "content": "final", "ts": 1787486411000},
  ]
  chat_id = _new_chat(client, auth, messages)
  _run(db, chat_id, task_status="completed")
  _run(db, chat_id, run_id="resume", root_id="root", start=10, end=15)
  spy = Mock(wraps=goal_plans.serialize_plan)
  monkeypatch.setattr(goal_plans, "serialize_plan", spy)
  with SessionLocal() as cold, _selects() as statements:
    result = goal_plans.terminal_goal_summaries_by_message_index(
      cold, chat_id, messages, message_start=start, message_end=end,
    )
  assert spy.call_count == int(expected)
  assert list(result) == ([3] if expected else [])
  assert not _transcript_reads(statements)
  if not expected:
    assert not any("chat_goals.plan_json" in sql for sql in statements)
  else:
    assert result[3][0]["plan"]["summary"]["can_complete"] is True


@pytest.mark.parametrize("status,task_status,expected", [
  ("failed", "pending", None), ("completed", "pending", None),
  ("completed", "completed", "completed"),
])
def test_history_preserves_failed_and_unfinished_goal_semantics(
  client, auth, db, status, task_status, expected,
):
  messages = [{"role": "assistant", "content": "answer", "ts": 1787486401000}]
  chat_id = _new_chat(client, auth, messages)
  _run(db, chat_id, status=status, task_status=task_status)
  with SessionLocal() as cold:
    result = goal_plans.terminal_goal_summaries_by_message_index(
      cold, chat_id, messages,
    )
  assert (result[0][0]["status"] if result else None) == expected


def test_edit_diffs_without_candidates_never_hydrates_bodies_after_writer_fence(client, auth):
  chat_id = _new_chat(client, auth)
  with _selects() as statements:
    response = client.get(f"/api/chats/{chat_id}/edit-diffs", headers=auth)
  assert response.status_code == 200, response.text
  assert not _transcript_reads(statements)


def test_edit_diffs_barrier_failure_does_not_read_transcript(
  client, auth, monkeypatch,
):
  from app import chat_writer
  chat_id = _new_chat(client, auth)
  monkeypatch.setattr(
    chat_writer, "get_writer", Mock(side_effect=RuntimeError("unavailable")),
  )
  with _selects() as statements:
    response = client.get(f"/api/chats/{chat_id}/edit-diffs", headers=auth)
  assert response.status_code == 503
  assert not _transcript_reads(statements)


@pytest.mark.parametrize("change", ["transcript", "deletion"])
def test_edit_diffs_rechecks_authoritative_state_after_fence(
  client, auth, monkeypatch, change,
):
  from app.routes import chats
  chat_id = _new_chat(client, auth)
  original = chats._drain_writer_before_sidecar_read

  def fence(db, requested_id, sidecar):
    # Release the request snapshot before simulating a concurrent committed write.
    db.rollback()
    if change == "transcript":
      get_writer().submit(ReplaceTranscript(chat_id=chat_id, messages=[{
        "role": "assistant", "content": "edited", "blocks": [{
          "type": "tool", "tool": "Edit", "tool_use_id": "fresh",
          "edit_preview": {"diff": "+new committed text"},
        }],
      }])).result(timeout=5)
    else:
      with SessionLocal() as writer:
        writer.get(models.Chat, chat_id).deleted_at = datetime.now(UTC)
        writer.commit()
    original(db, requested_id, sidecar)

  monkeypatch.setattr(chats, "_drain_writer_before_sidecar_read", fence)
  response = client.get(f"/api/chats/{chat_id}/edit-diffs", headers=auth)
  if change == "deletion":
    assert response.status_code == 404
  else:
    assert response.status_code == 200, response.text
    assert "+new committed text" in response.text


def test_detail_history_with_many_goals_reads_transcript_only_once(
  client, auth, db, monkeypatch,
):
  messages = [{
    "role": "assistant", "content": f"Answer {i}",
    "ts": 1787486401000 + i * 10000,
  } for i in range(6)]
  chat_id = _new_chat(client, auth, messages)
  for i in range(6):
    _run(
      db, chat_id, run_id=f"run-{i}", goal_id=f"goal-{i}",
      start=i * 10, end=i * 10 + 5,
    )
  spy = Mock(wraps=goal_plans.serialize_plan)
  monkeypatch.setattr(goal_plans, "serialize_plan", spy)
  with _selects() as statements:
    response = client.get(f"/api/chats/{chat_id}?limit=1", headers=auth)
  assert response.status_code == 200, response.text
  assert len(_transcript_reads(statements)) == 1
  body = response.json()
  assert body["offset"] == 5
  assert body["messages"][0]["goal_summaries"][0]["id"] == "goal-5"
  # The current Goal can also be presented separately; older off-page plans cannot.
  assert {call.args[1].goal_id for call in spy.call_args_list} == {"goal-5"}


def test_detail_history_never_reads_native_handoffs_of_finished_goals(
  client, auth, db, monkeypatch,
):
  """Each finished Goal on the page skips the chat-wide native progress reads."""
  from app import chat_handoffs
  messages = [{
    "role": "assistant", "content": f"Answer {i}",
    "ts": 1787486401000 + i * 10000,
  } for i in range(4)]
  chat_id = _new_chat(client, auth, messages)
  for i in range(4):
    _run(
      db, chat_id, run_id=f"run-{i}", goal_id=f"goal-{i}",
      start=i * 10, end=i * 10 + 5,
    )
  native = Mock(wraps=chat_handoffs.native_goal_handoffs)
  monkeypatch.setattr(chat_handoffs, "native_goal_handoffs", native)
  response = client.get(f"/api/chats/{chat_id}?compact=true&limit=200", headers=auth)
  assert response.status_code == 200, response.text
  summaries = [goal["id"] for message in response.json()["messages"]
               for goal in message.get("goal_summaries", ())]
  assert summaries == ["goal-0", "goal-1", "goal-2", "goal-3"]
  assert native.call_count == 0


def test_cold_runtime_with_an_open_card_never_reads_transcript(
  client, auth, db,
):
  """Who moves next is the chat's open card, not a per-Goal author lookup."""
  chat_id = _new_chat(client, auth, [{
    "id": "root", "role": "assistant", "content": "Approval needed", "ts": 1,
    "blocks": [{
      "type": "question", "question_id": "card",
      "response_mode": "continuation", "questions": [],
    }],
  }])
  _run(db, chat_id)
  db.get(models.Chat, chat_id).pending_question_id = "card"
  db.get(models.ChatGoal, "goal").status = "open"
  db.commit()
  with _selects() as statements:
    response = client.get(f"/api/chats/{chat_id}/runtime", headers=auth)
  assert response.status_code == 200, response.text
  body = response.json()
  assert body["pending_question_id"] == "card"
  assert body["goal"]["status"] == "paused"
  assert "wait_kind" not in body["goal"]
  assert not _transcript_reads(statements)


@pytest.mark.parametrize("positioned", [True, False])
@pytest.mark.parametrize("compact", [True, False])
def test_goal_completion_reply_is_decoded_only_without_a_stored_position(
  client, auth, db, monkeypatch, positioned, compact,
):
  """A Goal turn's whole reply is decoded for placement only when needed.

  Coordinates mark every row with an ``update_goal`` call; their blocks are
  read only by the legacy receipt search for a Goal without an immutable
  outcome position. Either way the cards match an eager full decode.
  """
  import json

  from app import transcript_rows
  from app.chat_transcript import materialized_metadata
  from tests.goal_fixtures import goal_run

  base = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
  blocks = [
    {"type": "text", "content": "x" * 200_000},
    {"type": "tool", "tool": "mobius_control:update_goal",
     "input": json.dumps({"complete": True}), "output": "Goal completed",
     "status": "done", "output_exit_code": 0, "tool_use_id": "complete-call"},
    {"type": "text", "content": "Done"},
  ]
  chat_id = _new_chat(client, auth, [
    {"role": "user", "content": "start"},
    {"role": "assistant", "id": "goal-run", "blocks": blocks,
     "ts": int((base + timedelta(seconds=4)).timestamp() * 1000)},
    {"role": "user", "content": "thanks"},
    {"role": "assistant", "id": "later-run", "content": "later",
     "ts": int((base + timedelta(seconds=60)).timestamp() * 1000)},
  ])
  db.add(goal_run(db, id="goal-run", root_run_id="goal-run", chat_id=chat_id,
                  status="completed", provider="codex", goal_objective="Ship",
                  goal_id="goal", started_at=base, ended_at=base + timedelta(seconds=5)))
  db.flush()
  goal = db.get(models.ChatGoal, "goal")
  goal.status = "completed"
  goal.completed_at = base + timedelta(seconds=4)
  goal.completion_run_id = "goal-run"
  if positioned:
    db.add(models.ChatActivityPosition(
      chat_id=chat_id, event_id="goal-outcome:goal",
      position={"assistant_message_id": "goal-run", "block_key": "tool:complete-call"},
    ))
  db.commit()

  loads = []
  value = transcript_rows.GoalCompletionBlocks.value
  monkeypatch.setattr(transcript_rows.GoalCompletionBlocks, "value",
                      lambda self: loads.append(self) or value(self))
  response = client.get(
    f"/api/chats/{chat_id}?limit=20&compact={str(compact).lower()}", headers=auth)
  assert response.status_code == 200, response.text
  cards = [block for block in response.json()["messages"][1]["blocks"]
           if block.get("type") == "goal_history"]
  assert [card["summary"]["completion_tool_use_id"] for card in cards] == ["complete-call"]
  assert bool(loads) is not positioned

  with SessionLocal() as cold:
    chat = cold.get(models.Chat, chat_id)
    coordinates = materialized_metadata(chat)
    assert [isinstance(row.get("blocks"), transcript_rows.GoalCompletionBlocks)
            for row in coordinates] == [False, True, False, False]
    eager = [{**row, "blocks": body["blocks"]} if "blocks" in row else row
             for row, body in zip(coordinates, transcript_rows.history(chat))]
    assert coordinates[1]["blocks"] == blocks
    assert (goal_plans.terminal_goal_summaries_by_message_index(cold, chat_id, coordinates)
            == goal_plans.terminal_goal_summaries_by_message_index(cold, chat_id, eager))
