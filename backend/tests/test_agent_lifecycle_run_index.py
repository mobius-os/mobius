"""Boot's agent-lifecycle reconcile reads a covering index, not every run row.

Each ``chat_runs`` row keeps its large ``usage_json`` ahead of the columns the
reconcile compares, so scanning the table read every row and its overflow pages
from a cold disk on every restart (migration 0122 adds the index).
"""
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

import app.schema_migrations as migrations
from app import models
from app.agent_lifecycle import reconcile_run_updates
from app.schema_migrations import run_migrations, schema_migration_history

PREVIOUS_RELEASE_SCHEMA = Path(__file__).parent / "fixtures" / "schema_0013.sql"
INDEX_MIGRATION = "0122_chat_run_lifecycle_snapshot_index"
INDEX = "ix_chat_runs_lifecycle_snapshot"


def _migrations_before(target: str) -> tuple:
  versions = [version for version, _migration in migrations._SCHEMA_MIGRATIONS]
  return migrations._SCHEMA_MIGRATIONS[:versions.index(target)]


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


def _previous_release_engine(tmp_path, monkeypatch):
  db_path = tmp_path / "previous-release.db"
  with sqlite3.connect(db_path) as connection:
    connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
  eng = create_engine(f"sqlite:///{db_path}")
  monkeypatch.setattr(
    migrations, "_SCHEMA_MIGRATIONS", _migrations_before(INDEX_MIGRATION),
  )
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  monkeypatch.undo()
  return eng


def test_upgraded_database_gets_the_covering_index_from_the_ledger(
  tmp_path, monkeypatch,
):
  eng = _previous_release_engine(tmp_path, monkeypatch)
  try:
    # The ORM declares the index, so create_all alone would add it to a fresh
    # database; an existing one only gets it through the migration.
    with eng.begin() as conn:
      conn.exec_driver_sql(f"DROP INDEX IF EXISTS {INDEX}")
    assert f"USING COVERING INDEX {INDEX}" not in _reconcile_plan(eng)

    run_migrations(eng)
    migrations._add_chat_run_lifecycle_snapshot_index(eng)  # Idempotent retry.

    assert f"SCAN chat_runs USING COVERING INDEX {INDEX}" in _reconcile_plan(eng)
    assert INDEX_MIGRATION in {
      row["version"] for row in schema_migration_history(eng)
    }
    assert migrations.mapped_schema_gaps(eng) == []
  finally:
    eng.dispose()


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


@pytest.mark.parametrize("missing", ["status", "ended_at"])
def test_migration_skips_a_chat_runs_table_lacking_a_compared_column(
  tmp_path, missing,
):
  eng = create_engine(f"sqlite:///{tmp_path / 'older.db'}")
  try:
    columns = {
      name: "TEXT" for name in
      ("id", "chat_id", "provider", "status", "started_at", "ended_at")
      if name != missing
    }
    with eng.begin() as conn:
      conn.exec_driver_sql(
        "CREATE TABLE chat_runs ("
        + ", ".join(f"{name} {kind}" for name, kind in columns.items()) + ")"
      )

    migrations._add_chat_run_lifecycle_snapshot_index(eng)

    with eng.connect() as conn:
      assert conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE name = ?", (INDEX,),
      ).first() is None
  finally:
    eng.dispose()
