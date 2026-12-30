"""The migration runner and its ledger, from a new database and from v0.0.4.

Migrations at or below the upgrade floor are deleted; a new database gets
their schema from ``create_all`` and ``schema_baseline`` and records their IDs
(COMPATIBILITY.md, "Raising the upgrade floor").
"""

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from app import models
import app.schema_baseline as baseline
import app.schema_migrations as migrations
from app.data_floor import FLOOR_MIGRATIONS, data_floor_refusal
from app.schema_migrations import run_migrations, schema_migration_history

FLOOR_SCHEMA = Path(__file__).parent / "fixtures" / "schema_v0_0_4.sql"
CURRENT = [version for version, _migration in migrations._SCHEMA_MIGRATIONS]
# The rest of CURRENT waits to be deleted after the floor was raised over it.
ABOVE_FLOOR = [version for version in CURRENT if version not in FLOOR_MIGRATIONS]


def _versions(eng) -> list[str]:
  return [row["version"] for row in schema_migration_history(eng)]


def _new_database(path: Path):
  eng = create_engine(f"sqlite:///{path}")
  models.Base.metadata.create_all(bind=eng)
  return eng


def test_a_floor_database_upgrades_to_current_orm(tmp_path, monkeypatch):
  """The real boot order must close every ORM gap on an existing install.

  Fresh databases are insufficient evidence because ``create_all`` creates
  current tables and columns before migrations run. The frozen fixture is a
  real new database of v0.0.4, the upgrade floor, with its ledger. Loading it
  first makes a newly declared column observable unless a new migration adds
  it."""
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  path = tmp_path / "v004.db"
  with sqlite3.connect(path) as connection:
    connection.executescript(FLOOR_SCHEMA.read_text(encoding="utf-8"))
    connection.execute("INSERT INTO owner (id, username, hashed_password, provider, "
                       "auto_resume_on_limit_default, token_epoch, auth_mode) "
                       "VALUES (1, 'o', 'x', 'claude', 0, 0, 'password')")
    floor_rows = connection.execute("SELECT version, applied_at FROM schema_migrations").fetchall()
  eng = create_engine(f"sqlite:///{path}")
  # Production creates new tables first, then upgrades existing ones.
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  first = schema_migration_history(eng)
  run_migrations(eng)

  assert migrations.mapped_schema_gaps(eng) == []
  assert schema_migration_history(eng) == first
  assert {version for version, _at in floor_rows} == FLOOR_MIGRATIONS
  # Rows of deleted migrations stay as they were; only later ones are added.
  assert _versions(eng)[:len(floor_rows)] == [version for version, _at in sorted(
    floor_rows, key=lambda row: (row[1], row[0]))]
  assert _versions(eng)[len(floor_rows):] == ABOVE_FLOOR
  eng.dispose()


def test_a_new_database_runs_each_later_migration_and_records_the_floor(tmp_path, monkeypatch):
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  eng = _new_database(tmp_path / "new.db")
  ran = []
  monkeypatch.setattr(migrations, "_SCHEMA_MIGRATIONS", tuple(
    (version, lambda _eng, version=version: ran.append(version)) for version in CURRENT
  ))
  run_migrations(eng)
  first = schema_migration_history(eng)
  run_migrations(eng)

  assert ran == CURRENT
  assert schema_migration_history(eng) == first
  assert set(_versions(eng)) == FLOOR_MIGRATIONS | set(CURRENT)
  assert migrations.mapped_schema_gaps(eng) == []
  with eng.connect() as conn:
    triggers = {row[0] for row in conn.exec_driver_sql(
      "SELECT name FROM sqlite_master WHERE type = 'trigger'")}
  assert set(baseline.TRANSCRIPT_TRIGGERS) | set(baseline.IDENTITY_TRIGGERS) <= triggers
  eng.dispose()


def test_a_registered_migration_runs_although_the_floor_was_raised_over_it(
  tmp_path, monkeypatch,
):
  """Raising the floor comes before its migrations are deleted. Until then a new
  database still needs what they do, and only they record it."""
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  monkeypatch.setattr(migrations, "FLOOR_MIGRATIONS", FLOOR_MIGRATIONS | set(CURRENT))
  ran = []
  monkeypatch.setattr(migrations, "_SCHEMA_MIGRATIONS", tuple(
    (version, lambda _eng, version=version: ran.append(version)) for version in CURRENT
  ))
  eng = _new_database(tmp_path / "new.db")
  run_migrations(eng)

  assert ran == CURRENT
  assert set(_versions(eng)) == FLOOR_MIGRATIONS | set(CURRENT)
  eng.dispose()


def test_a_database_with_chats_but_no_ledger_is_not_recorded_as_current(tmp_path, monkeypatch):
  """A partial restore keeps its rows and gets no receipt for work not done."""
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  eng = _new_database(tmp_path / "partial.db")
  with eng.begin() as conn:
    conn.execute(models.Chat.__table__.insert().values(id="kept", title="Kept"))
  with pytest.raises(RuntimeError, match="data_floor_not_met: this database holds data"):
    run_migrations(eng)
  assert _versions(eng) == []
  eng.dispose()


def test_a_first_start_cut_off_in_the_baseline_records_nothing_and_starts_over(
  tmp_path, monkeypatch,
):
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  eng = _new_database(tmp_path / "new.db")
  install = baseline.install_baseline

  def cut_off(conn):
    install(conn)
    raise RuntimeError("stopped")

  monkeypatch.setattr(migrations, "install_baseline", cut_off)
  with pytest.raises(RuntimeError, match="stopped"):
    run_migrations(eng)
  assert _versions(eng) == []
  with eng.begin() as conn:  # As if cut off between two statements.
    conn.exec_driver_sql("DROP TRIGGER chats_deleted")
  monkeypatch.undo()
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  run_migrations(eng)
  assert set(_versions(eng)) == FLOOR_MIGRATIONS | set(CURRENT)
  with eng.connect() as conn:
    assert conn.exec_driver_sql(
      "SELECT count(*) FROM sqlite_master WHERE name = 'chats_deleted'").scalar() == 1
  eng.dispose()


def test_a_first_start_cut_off_in_a_later_migration_is_not_recorded_until_it_finishes(tmp_path, monkeypatch):
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  eng = _new_database(tmp_path / "new.db")
  attempts = []

  def fail_once(_eng):
    attempts.append(1)
    if len(attempts) == 1:
      raise RuntimeError("stopped")

  monkeypatch.setattr(migrations, "_SCHEMA_MIGRATIONS", (("9000_later", fail_once),))
  with pytest.raises(RuntimeError, match="stopped"):
    run_migrations(eng)
  assert _versions(eng) == []
  run_migrations(eng)
  assert set(_versions(eng)) == FLOOR_MIGRATIONS | {"9000_later"}
  install = []
  monkeypatch.setattr(migrations, "install_baseline", install.append)
  run_migrations(eng)
  assert install == [] and len(attempts) == 2  # Finished: nothing is redone.
  eng.dispose()


@pytest.mark.parametrize("recorded", [0, 1, len(FLOOR_MIGRATIONS) - 1])
def test_a_first_start_the_floor_release_began_can_finish_here(tmp_path, monkeypatch, recorded):
  """Its tables are the floor's, so they lack what later migrations add."""
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  path = tmp_path / "cut-off.db"
  with sqlite3.connect(path) as connection:
    connection.executescript(FLOOR_SCHEMA.read_text(encoding="utf-8"))
    connection.execute("DELETE FROM schema_migrations WHERE version NOT IN "
                       "(SELECT version FROM schema_migrations ORDER BY version LIMIT ?)",
                       (recorded,))
    # Its migrations made this index, which fills its own tables, then replaced it.
    connection.execute("CREATE VIRTUAL TABLE chat_search_fts USING fts5(text)")
  assert data_floor_refusal(f"sqlite:///{path}") is None
  eng = create_engine(f"sqlite:///{path}")
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  assert migrations.mapped_schema_gaps(eng) == []
  assert set(_versions(eng)) == FLOOR_MIGRATIONS | set(CURRENT)
  eng.dispose()


def test_a_first_start_an_older_version_cut_off_gets_every_index_and_current_trigger(
  tmp_path, monkeypatch,
):
  """Its tables predate indexes now declared on the models, which create_all
  never adds to an existing table, and it may hold triggers since retired."""
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  eng = _new_database(tmp_path / "older.db")
  with eng.begin() as conn:
    conn.exec_driver_sql("DROP INDEX ix_chats_drawer_v2")
    conn.exec_driver_sql("DROP INDEX ix_goal_dependencies_pending_delivery")
    conn.exec_driver_sql(
      "CREATE TRIGGER chats_deleted AFTER DELETE ON chats BEGIN "
      "DELETE FROM chat_messages WHERE chat_id = OLD.id; END"
    )
    conn.exec_driver_sql("CREATE TABLE chat_search_docs (chat_id TEXT, text TEXT)")
    conn.exec_driver_sql(
      "CREATE TRIGGER chat_search_docs_ai AFTER INSERT ON chats BEGIN "
      "INSERT INTO chat_search_docs VALUES (NEW.id, NEW.title); END"
    )
  run_migrations(eng)
  with eng.connect() as conn:
    names = {row[0]: row[1] for row in conn.exec_driver_sql("SELECT name, sql FROM sqlite_master")}
  assert {"ix_chats_drawer_v2", "ix_goal_dependencies_pending_delivery"} <= names.keys()
  assert "chat_search_docs_ai" not in names
  assert "chat_transcript_damage" in names["chats_deleted"]
  eng.dispose()


def test_a_database_without_an_owner_but_older_tables_is_refused_not_recorded(tmp_path):
  """data_floor treats it as new; its tables say otherwise. Recording the
  floor would claim upgrades that never ran."""
  eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"))
  models.Base.metadata.create_all(bind=eng)
  with pytest.raises(RuntimeError, match="database_older_than_floor"):
    run_migrations(eng)
  assert not FLOOR_MIGRATIONS & set(_versions(eng)) - set(CURRENT)
  eng.dispose()


def test_an_owned_database_missing_floor_ids_is_never_recorded_as_at_the_floor(tmp_path):
  """Boot's floor check refuses it first; the runner refuses it too."""
  eng = _new_database(tmp_path / "owned.db")
  with Session(eng) as db:
    db.add(models.Owner(id=1, username="o", hashed_password="x"))
    db.commit()
  with pytest.raises(RuntimeError, match="data_floor_not_met"):
    run_migrations(eng)
  assert _versions(eng) == []
  eng.dispose()


def test_failed_migration_is_not_recorded_and_can_retry(tmp_path, monkeypatch):
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  eng = _new_database(tmp_path / "migration-retry.db")
  attempts = 0

  def fail_every_time(_eng):
    nonlocal attempts
    attempts += 1
    raise RuntimeError("interrupted migration")

  monkeypatch.setattr(
    migrations, "_SCHEMA_MIGRATIONS", (("9000_retry_contract", fail_every_time),),
  )
  for _ in range(2):
    with pytest.raises(RuntimeError, match="interrupted migration"):
      run_migrations(eng)
    assert "9000_retry_contract" not in _versions(eng)
  assert attempts == 2
  eng.dispose()


def test_fresh_app_schema_requires_nonempty_slug_and_source_dir(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'fresh-app-identity.db'}")
  models.Base.metadata.create_all(eng)
  columns = {column["name"]: column for column in inspect(eng).get_columns("apps")}
  assert columns["slug"]["nullable"] is False
  assert columns["source_dir"]["nullable"] is False
  checks = {
    item["name"] for item in inspect(eng).get_check_constraints("apps")
  }
  assert {"ck_apps_slug_nonempty", "ck_apps_source_dir_nonempty"} <= checks
  indexes = {item["name"] for item in inspect(eng).get_indexes("apps")}
  assert "ix_apps_source_dir" in indexes


def test_fresh_chat_schema_has_database_auto_resume_default():
  """Fresh create_all DDL must match the upgraded-table contract."""
  column = models.Chat.__table__.c.auto_resume_on_limit

  assert column.nullable is False
  assert column.default is not None
  assert column.server_default is not None
  assert str(column.server_default.arg).lower() == "false"
  restart = models.Chat.__table__.c.auto_resume_on_restart
  assert restart.nullable is False
  assert restart.default is not None
  assert restart.server_default is not None
  assert str(restart.server_default.arg).lower() == "true"


def test_fresh_owner_schema_has_auto_resume_default():
  column = models.Owner.__table__.c.auto_resume_on_limit_default

  assert column.nullable is False
  assert column.default is not None
  assert column.server_default is not None
  assert str(column.server_default.arg).lower() == "false"
  # Restart continuation is always on: there is no owner-default column.
  assert not hasattr(models.Owner.__table__.c, "auto_resume_on_restart_default")


def test_fresh_agent_coordination_delivery_defaults_to_next_turn():
  column = models.AgentCoordinationMessage.__table__.c.delivery
  assert column.nullable is False
  assert column.default.arg == "next_turn"
  assert column.server_default.arg == "next_turn"


def test_fresh_chat_run_has_nullable_peer_context_delivery_cursor():
  columns = models.ChatRun.__table__.c
  assert columns.peer_message_through_created_at.nullable is True
  assert columns.peer_message_through_id.nullable is True
  assert columns.peer_message_delivery_pending.nullable is True


def test_fresh_chat_run_has_nullable_activity_delivery_envelope():
  assert models.ChatRun.__table__.c.activity_delivery_json.nullable is True


def test_fresh_schema_does_not_recreate_retired_gauntlet_runtime(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
  models.Base.metadata.create_all(eng)

  assert {
    "gauntlet_runs", "gauntlet_tasks", "gauntlet_target_mutex",
  }.isdisjoint(inspect(eng).get_table_names())


def test_mapped_schema_gaps_reports_missing_columns(tmp_path):
  from app.database import Base
  from app.schema_migrations import mapped_schema_gaps

  eng = create_engine(f"sqlite:///{tmp_path / 'parity.db'}")
  Base.metadata.create_all(bind=eng)
  assert mapped_schema_gaps(eng) == []
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE apps DROP COLUMN connections_manage"))
  assert "apps.connections_manage" in mapped_schema_gaps(eng)
