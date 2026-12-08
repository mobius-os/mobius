"""The chat-writer actor's long-lived session must not pin a pooled connection.

The actor idles between commands, sometimes for a minute. A trailing SELECT
leaves a read transaction that pysqlite never reports as open, so the writer
once kept its connection checked out until the next command: the 15-58 s
"database held by background" warnings after every turn.
"""

from datetime import UTC, datetime

import pytest

from app import models
from app.chat_writer import (
  ChatWriterActor,
  CheckGeneratedFileCapacity,
  FinishRun,
  create_chat,
)
from app.database import SessionLocal, checked_out_connections


@pytest.fixture
def actor():
  writer = ChatWriterActor(session_factory=SessionLocal)
  writer.start()
  assert writer._session_ready.wait(timeout=5)
  try:
    yield writer
  finally:
    writer.stop(timeout=5)


def _seed_running_chat(chat_id: str, run_token: str) -> None:
  with SessionLocal() as db:
    db.add(create_chat(
      id=chat_id, title="Held connection", title_locked=False, messages=[],
      pending_messages=[], session_id="sess-1", provider="claude",
    ))
    db.add(models.ChatRun(
      id=run_token, chat_id=chat_id, status="running", provider="claude",
      started_at=datetime.now(UTC),
    ))
    db.commit()


def test_writer_returns_its_connection_after_a_command_whose_last_statement_is_a_select(
  actor,
):
  """FinishRun commits, then reads the goal runtime: a SELECT after the commit."""
  _seed_running_chat("c-select-tail", "rt-select-tail")
  baseline = checked_out_connections()

  actor.submit(
    FinishRun(chat_id="c-select-tail", run_token="rt-select-tail"),
  ).result(timeout=5)

  assert checked_out_connections() == baseline


def test_writer_returns_its_connection_after_a_read_only_command(actor):
  baseline = checked_out_connections()

  remaining = actor.submit(
    CheckGeneratedFileCapacity(chat_id="c-no-files"),
  ).result(timeout=5)

  assert remaining > 0
  assert checked_out_connections() == baseline
