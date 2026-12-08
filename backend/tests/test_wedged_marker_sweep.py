"""Finished-run marker recovery (`sweep_wedged_runs`) + limit classifier.

The sweep closes runs orphaned by a completed-but-unclosed turn WITHOUT
a process restart (a FAILED_LEAVE_MARKER terminal, or the late-promote gap),
which boot reconciliation would otherwise only fix on the next restart. It must
reap ONLY a definitively-finished turn — never a live turn, and never the
is_alive-false terminal window where `_complete_turn` is still finalizing (that
window is distinguished by a still-running broadcast).
"""
from sqlalchemy.orm import object_session
from app import transcript_rows
from app.chat_writer import create_chat

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app import chat as chat_mod
from app import models
from app.broadcast import create_broadcast
from app.chat_writer import Barrier, get_writer
from app.database import SessionLocal, engine
from app.runner_registry import RunnerKind, registry
from sqlalchemy import event


def _drain_writer():
  get_writer().submit(Barrier()).result(timeout=5)


def _seed(chat_id, *, age_secs=200, pending=None,
          messages=None, live_assistant=None, with_run=True):
  """Seed a chat + a running run started ``age_secs`` ago."""
  db = SessionLocal()
  try:
    started = datetime.now(UTC).replace(tzinfo=None) - timedelta(
      seconds=age_secs
    )
    c = create_chat(
      id=chat_id, title="t", messages=messages or [],
      live_assistant=live_assistant, pending_messages=pending or [],
      session_id="sess", provider="claude",
    )
    db.add(c)
    if with_run:
      db.add(models.ChatRun(
        id=f"rt-{chat_id}", chat_id=chat_id, status="running",
        provider="claude",
        started_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(
          seconds=age_secs
        ),
      ))
    db.commit()
  finally:
    db.close()


def _state(chat_id):
  db = SessionLocal()
  try:
    c = db.query(models.Chat).filter(models.Chat.id == chat_id).first()
    run = db.query(models.ChatRun).filter(
      models.ChatRun.chat_id == chat_id,
    ).order_by(
      models.ChatRun.started_at.desc(),
      models.ChatRun.id.desc(),
    ).first()
    return (
      (
        run.status
        if run is not None and run.status in models.NONTERMINAL_RUN_STATUSES
        else None
      ),
      list(c.pending_messages or []),
      list(transcript_rows.history(c)),
      c.live_assistant,
    )
  finally:
    db.close()


def _run_outcome(chat_id):
  db = SessionLocal()
  try:
    row = db.query(models.ChatRun).filter(
      models.ChatRun.chat_id == chat_id,
    ).one()
    return row.status
  finally:
    db.close()


def _sweep():
  db = SessionLocal()
  try:
    return asyncio.run(chat_mod.sweep_wedged_runs(db))
  finally:
    db.close()


def test_sweep_publishes_shell_run_finished_signal():
  """The sweep closes runs without a turn-body finally block, so IT owns the
  shell-level chat_run_finished signal — otherwise the drawer streaming marker
  never retires even though the run is durably settled."""
  published = []
  original = chat_mod._publish_chat_run_finished
  chat_mod._publish_chat_run_finished = lambda chat_id: published.append(chat_id)
  try:
    _seed("wedged-signal", age_secs=200)
    swept = _sweep()
    assert "wedged-signal" in swept
    assert "wedged-signal" in published
  finally:
    chat_mod._publish_chat_run_finished = original


def test_sweep_recovers_orphaned_turn_and_preserves_queue():
  _seed(
    "wedged-1",
    age_secs=200,
    pending=[{"id": "p1", "ts": 1, "text": "hi"}],
    messages=[{"role": "user", "content": "help", "ts": 10}],
  )
  swept = _sweep()
  _drain_writer()
  assert "wedged-1" in swept
  status, pending, messages, live = _state("wedged-1")
  assert status is None
  assert _run_outcome("wedged-1") == "interrupted"
  assert live is None
  assert [message["role"] for message in messages] == ["user", "assistant"]
  assert messages[-1]["blocks"] == [{
    "type": "error",
    "message": "This response could not be saved. You can resume the turn.",
    "resumable": True,
  }]
  # The queue is preserved for the next-send stale-pending self-heal.
  assert len(pending) == 1


def test_sweep_materializes_live_reply_before_interruption_marker():
  _seed(
    "wedged-live",
    messages=[{"role": "user", "content": "help", "ts": 10}],
    live_assistant={
      "role": "assistant",
      "content": "Partial answer",
      "ts": 11,
      "blocks": [{"type": "text", "content": "Partial answer"}],
    },
  )
  assert "wedged-live" in _sweep()
  _drain_writer()
  status, _pending, messages, live = _state("wedged-live")
  assert status is None
  assert live is None
  assert messages[-1]["ts"] == 11
  assert messages[-1]["content"] == "Partial answer"
  assert [block["type"] for block in messages[-1]["blocks"]] == [
    "text", "error",
  ]


def test_sweep_does_not_call_an_already_saved_reply_unsaved():
  """A turn whose reply was finalized but whose ending (the promote or Goal
  settlement after it) failed is swept too. Its response is in the
  transcript, so the note must say what actually failed, not "could not be
  saved"."""
  _seed(
    "wedged-saved",
    messages=[
      {"role": "user", "content": "help", "ts": 10},
      {"role": "assistant", "id": "rt-wedged-saved", "content": "Done.",
       "ts": 11, "blocks": [{"type": "text", "content": "Done."}]},
    ],
  )
  assert "wedged-saved" in _sweep()
  _drain_writer()
  status, _pending, messages, live = _state("wedged-saved")
  assert status is None
  assert live is None
  assert len(messages) == 2
  assert messages[-1]["content"] == "Done."
  assert messages[-1]["blocks"][-1] == {
    "type": "error",
    "message": chat_mod.WEDGED_SAVED_REPLY_MESSAGE,
    "resumable": True,
  }


def test_sweep_does_not_credit_an_earlier_id_less_reply_to_this_run():
  """A trailing id-less assistant row may belong to an earlier turn, so it
  never proves this run's reply was saved."""
  _seed(
    "wedged-legacy",
    messages=[
      {"role": "user", "content": "help", "ts": 10},
      {"role": "assistant", "content": "Earlier.", "ts": 11,
       "blocks": [{"type": "text", "content": "Earlier."}]},
    ],
  )
  assert "wedged-legacy" in _sweep()
  _drain_writer()
  _status, _pending, messages, _live = _state("wedged-legacy")
  assert messages[-1]["blocks"][-1]["message"] == (
    "This response could not be saved. You can resume the turn."
  )


def test_sweep_credits_exact_reply_in_terminal_segment():
  _seed(
    "wedged-terminal-positive",
    messages=[
      {"role": "user", "content": "first", "ts": 1},
      {"role": "assistant", "id": "rt-wedged-terminal-positive",
       "content": "Old", "ts": 2,
       "blocks": [{"type": "text", "content": "Old"}]},
      {"role": "user", "content": "steer", "ts": 3},
      {"role": "assistant", "id": "rt-wedged-terminal-positive:assistant:1",
       "content": "New", "ts": 4,
       "blocks": [{"type": "text", "content": "New"}]},
    ],
  )
  assert "wedged-terminal-positive" in _sweep()
  _drain_writer()
  _status, _pending, messages, _live = _state("wedged-terminal-positive")
  assert messages[1]["blocks"] == [{"type": "text", "content": "Old"}]
  assert len(messages) == 4
  assert messages[-1]["id"] == "rt-wedged-terminal-positive:assistant:1"
  assert messages[-1]["blocks"][-1]["message"] == (
    chat_mod.WEDGED_SAVED_REPLY_MESSAGE
  )


def test_sweep_does_not_patch_pre_steer_reply_after_later_user_input():
  _seed(
    "wedged-terminal-negative",
    messages=[
      {"role": "user", "content": "first", "ts": 1},
      {"role": "assistant", "id": "rt-wedged-terminal-negative",
       "content": "Before steer", "ts": 2,
       "blocks": [{"type": "text", "content": "Before steer"}]},
      {"role": "user", "content": "steer", "ts": 3},
    ],
  )
  assert "wedged-terminal-negative" in _sweep()
  _drain_writer()
  _status, _pending, messages, _live = _state("wedged-terminal-negative")
  assert messages[1]["blocks"] == [{"type": "text", "content": "Before steer"}]
  assert messages[-2]["content"] == "steer"
  assert len(messages) == 4
  assert messages[-1]["id"] == "rt-wedged-terminal-negative:assistant:1"
  assert len({message.get("id") for message in messages if message.get("id")}) == 2
  assert messages[-1]["blocks"][-1]["message"] == (
    "This response could not be saved. You can resume the turn."
  )


def test_sweep_keeps_unanswered_question_terminal_without_second_resume():
  _seed(
    "wedged-question",
    messages=[{"role": "user", "content": "choose", "ts": 10}],
    live_assistant={
      "role": "assistant",
      "content": "",
      "ts": 11,
      "blocks": [{
        "type": "question",
        "id": "direction",
        "question": "Which direction?",
        "options": [{"label": "A"}, {"label": "B"}],
      }],
    },
  )
  assert "wedged-question" in _sweep()
  _drain_writer()
  _status, _pending, messages, _live = _state("wedged-question")
  blocks = messages[-1]["blocks"]
  assert [block["type"] for block in blocks] == ["error", "question"]
  assert "resumable" not in blocks[0]
  assert blocks[1]["id"] == "direction"


def test_sweep_skips_recent_turn():
  # Younger than the floor: a just-started turn whose state hasn't settled.
  _seed("recent-1", age_secs=5)
  swept = _sweep()
  _drain_writer()
  assert "recent-1" not in swept
  assert _state("recent-1")[0] == "running"


def test_wedged_candidate_query_does_not_load_transcripts():
  _seed("wedged-projection", age_secs=200)
  db = SessionLocal()
  try:
    chat = db.get(models.Chat, "wedged-projection")
    transcript_rows.replace_all(object_session(chat), chat, [{"role": "assistant", "content": "x" * 1_000_000}])
    db.commit()
  finally:
    db.close()

  statements = []

  def capture(_conn, _cursor, statement, _parameters, _context, _many):
    if (
      "FROM chat_runs JOIN chats" in statement
      and "chat_runs.started_at <" in statement
    ):
      statements.append(statement)

  event.listen(engine, "before_cursor_execute", capture)
  try:
    _sweep()
  finally:
    event.remove(engine, "before_cursor_execute", capture)
  _drain_writer()

  assert len(statements) == 1
  projection = statements[0].split("FROM chat_runs", 1)[0]
  assert "chat_runs.id" in projection
  assert "chats.messages" not in projection


def test_sweep_skips_turn_with_running_broadcast():
  # The is_alive-false-but-still-finalizing terminal window: _complete_turn has
  # not yet called bc.mark_completed(), so the broadcast is still running.
  _seed("finalizing-1", age_secs=200)
  bc = create_broadcast("finalizing-1")
  assert bc.running
  try:
    swept = _sweep()
  finally:
    bc.mark_completed()
  _drain_writer()
  assert "finalizing-1" not in swept
  assert _state("finalizing-1")[0] == "running"


def test_sweep_reaps_after_broadcast_completed():
  # Same chat once its broadcast has completed (turn truly done) is reaped.
  _seed("done-bc-1", age_secs=200)
  bc = create_broadcast("done-bc-1")
  bc.mark_completed()
  swept = _sweep()
  _drain_writer()
  assert "done-bc-1" in swept
  assert _state("done-bc-1")[0] is None


def test_sweep_skips_when_no_run_record():
  # No durable run means there is no recovery candidate.
  _seed("norun-1", age_secs=200, with_run=False)
  swept = _sweep()
  _drain_writer()
  assert "norun-1" not in swept
  assert _state("norun-1")[0] is None


class _LiveHandle:
  """A registered runner handle; records any attempt to stop it."""

  def __init__(self, chat_id):
    self.chat_id = chat_id
    self.kind = RunnerKind.CLAUDE_SDK
    self.stop_calls = 0
    self.force_calls = 0

  async def stop(self, timeout: float = 2.0) -> bool:
    self.stop_calls += 1
    return True

  async def force_stop(self, timeout: float = 5.0) -> bool:
    self.force_calls += 1
    return True


@pytest.mark.parametrize("runner", ["starting", "registered"])
def test_sweep_never_tears_down_a_live_runner_however_quiet(runner):
  # Silence is not a hang: a native helper can keep a turn quiet for many
  # minutes. While a runner exists the sweep leaves the run alone.
  _seed("quiet-live", age_secs=3600)
  handle = _LiveHandle("quiet-live")
  if runner == "starting":
    registry.mark_starting("quiet-live")
  else:
    registry.register(handle)
  try:
    swept = _sweep()
  finally:
    registry.reset_for_tests()
  _drain_writer()
  assert "quiet-live" not in swept
  assert (handle.stop_calls, handle.force_calls) == (0, 0)
  assert _state("quiet-live")[0] == "running"
