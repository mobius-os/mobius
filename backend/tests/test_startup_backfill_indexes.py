"""Startup backfills must not read every chat's inline legacy transcript.

SQLite stores a chat's legacy transcript before most later columns, so a
statement that reads such a column from every row walks every transcript's
overflow chain. On a cold page cache (every boot) the session-link backfill
alone took about 13 s on a mature instance. Two partial indexes answer both
backfills from index pages alone.
"""

from sqlalchemy import event, text

from app import models, schema_migrations
from app.chat_writer import create_chat
from app.database import engine
from app.session_links import backfill_current_session_links
from app.system_prompts import backfill_started_chat_prompt_snapshots

INDEXES = ("ix_chats_session_claims", "ix_chats_without_prompt_snapshot")


def _seed_chats(db) -> None:
  db.add(create_chat(
    id="claimed-chat", title="t", provider="claude", session_id="claude-session",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
  ))
  db.add(create_chat(id="draft-chat", title="t", provider="claude", messages=[]))
  db.commit()


def _chat_plans(statements: list[tuple], marker: str) -> list[str]:
  """EXPLAIN QUERY PLAN detail lines of the one captured statement naming ``marker``."""
  ((statement, params),) = [item for item in statements if marker in item[0]]
  with engine.connect() as conn:
    return [
      row[-1]
      for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)
    ]


def _capture_chat_selects():
  statements: list[tuple] = []

  def capture(_conn, _cursor, statement, params, _context, _many):
    if statement.lstrip().startswith("SELECT") and "FROM chats" in statement:
      statements.append((statement, params))

  return statements, capture


def test_session_link_backfill_reads_claims_from_a_covering_index(db):
  _seed_chats(db)
  statements, capture = _capture_chat_selects()
  event.listen(engine, "before_cursor_execute", capture)
  try:
    added = backfill_current_session_links(db)
  finally:
    event.remove(engine, "before_cursor_execute", capture)

  assert added == 1
  plan = _chat_plans(statements, "chats.session_id AS chats_session_id")
  assert any("COVERING INDEX ix_chats_session_claims" in line for line in plan), plan


def test_prompt_snapshot_backfill_finds_unsnapshotted_chats_through_its_index(db):
  _seed_chats(db)
  statements, capture = _capture_chat_selects()
  event.listen(engine, "before_cursor_execute", capture)
  try:
    captured = backfill_started_chat_prompt_snapshots(db, lambda chat: "base")
  finally:
    event.remove(engine, "before_cursor_execute", capture)

  assert captured == 1  # the started chat; the empty draft stays a live preview
  plan = _chat_plans(statements, "system_prompt_snapshot_id IS NULL")
  assert any("ix_chats_without_prompt_snapshot" in line for line in plan), plan
  assert not any(line.startswith("SCAN chats") and "INDEX" not in line for line in plan), plan


def _index_names() -> set[str]:
  with engine.connect() as conn:
    return {
      name for (name,) in conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'chats'"
      ))
    }


def test_existing_database_gains_the_backfill_indexes_from_the_migration():
  with engine.begin() as conn:
    for name in INDEXES:
      conn.execute(text(f"DROP INDEX IF EXISTS {name}"))
  assert not set(INDEXES) & _index_names()

  schema_migrations._add_chat_startup_backfill_indexes(engine)
  schema_migrations._add_chat_startup_backfill_indexes(engine)  # idempotent retry

  assert set(INDEXES) <= _index_names()
  assert models.Chat.__table__.indexes  # fresh databases get them from the model
  assert set(INDEXES) <= {index.name for index in models.Chat.__table__.indexes}
