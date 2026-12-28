"""Boot's agent-lifecycle reconcile reads a covering index, not every run row.

Each ``chat_runs`` row keeps its large ``usage_json`` ahead of the columns the
reconcile compares, so scanning the table read every row and its overflow pages
from a cold disk on every restart.
"""

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app import models
from app.agent_lifecycle import reconcile_run_updates
from app.schema_migrations import run_migrations

INDEX = "ix_chat_runs_lifecycle_snapshot"


def _reconcile_plan(eng) -> str:
  """The query plan of the SELECT ``reconcile_run_updates`` really runs."""
  statements = []

  @event.listens_for(eng, "before_cursor_execute")
  def capture(_conn, _cursor, statement, parameters, _context, _many):
    statements.append((statement, parameters))

  try:
    with Session(eng) as db:
      reconcile_run_updates(db)
  finally:
    event.remove(eng, "before_cursor_execute", capture)
  statement, parameters = next(
    pair for pair in statements if "FROM chat_runs" in pair[0]
  )
  with eng.connect() as conn:
    plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
    return " ".join(row[-1] for row in plan)


def test_fresh_database_scans_the_covering_index_not_the_table(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
  try:
    models.Base.metadata.create_all(bind=eng)
    run_migrations(eng)

    assert f"SCAN chat_runs USING COVERING INDEX {INDEX}" in _reconcile_plan(eng)
  finally:
    eng.dispose()


def test_covering_index_holds_exactly_the_columns_the_reconcile_reads(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'columns.db'}")
  try:
    models.Base.metadata.create_all(bind=eng)
    with eng.connect() as conn:
      columns = [
        row[2] for row in conn.exec_driver_sql(f"PRAGMA index_info({INDEX})")
      ]
    assert columns == [
      "id", "chat_id", "provider", "status", "started_at", "ended_at",
    ]
  finally:
    eng.dispose()
