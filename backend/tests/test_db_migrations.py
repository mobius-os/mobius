import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import String, create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models
from app.chat_writer import create_chat
import app.schema_migrations as migrations
from app.schema_baseline import TRANSCRIPT_TRIGGERS
from app.config import get_settings
from app.schema_migrations import (
  _agent_lifecycle_width_migrations,
  run_migrations,
  schema_migration_history,
)


PREVIOUS_RELEASE_SCHEMA = (
  Path(__file__).parent / "fixtures" / "schema_0013.sql"
)


def _create_schema_with_historical_goal_snapshots(eng):
  """Supply the retired columns when simulating an already-migrated release.

  Current ORM metadata omits run-owned plans. A historical migration test must
  still create those columns before claiming their migration was applied.
  """
  models.Base.metadata.create_all(eng)
  migrations._add_chat_run_goal_plan(eng)


def test_legacy_helper_interruption_column_upgrades_idempotently(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'legacy-helper.db'}")
  models.Base.metadata.create_all(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE delegations DROP COLUMN interrupted_at"))

  migrations._add_legacy_helper_interruption(eng)
  migrations._add_legacy_helper_interruption(eng)

  columns = {column["name"] for column in inspect(eng).get_columns("delegations")}
  assert "interrupted_at" in columns


def test_autopilot_block_upgrade_preserves_legacy_pause_intent(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'autopilot-upgrade.db'}")
  models.Base.metadata.create_all(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE contribution_autopilot DROP COLUMN blocked_at"))
    conn.execute(text(
      "INSERT INTO contribution_autopilot "
      "(app_id, record_id, enabled, state, rounds_used, max_rounds, consecutive_failures) "
      "VALUES (1, 'legacy-pause', 0, 'idle', 2, 5, 0)"
    ))
  migrations._add_autopilot_blocked_at(eng)
  migrations._add_autopilot_blocked_at(eng)
  with Session(eng) as session:
    row = session.get(models.ContributionAutopilot, (1, "legacy-pause"))
    assert row.enabled is False and row.state == "idle"
    assert row.blocked_at is None
    assert row.rounds_used == 2


def _migration_versions_before(target: str) -> list[str]:
  """Select historical setup by identity, independent of future appends."""
  versions = [version for version, _migration in migrations._SCHEMA_MIGRATIONS]
  return versions[:versions.index(target)]


def _fill_previous_release_transcripts(eng):
  """Earlier migrations read the previous release's ``chats.messages``, which
  0123 retires. A test database built from the current models gets that
  column back, holding each chat's rows exactly as release 1's mirror did."""
  with eng.begin() as conn:
    columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(chats)")}
    if "messages" not in columns:
      conn.exec_driver_sql("ALTER TABLE chats ADD COLUMN messages JSON NOT NULL DEFAULT '[]'")
    for (chat_id,) in conn.exec_driver_sql(
        "SELECT DISTINCT chat_id FROM chat_messages").fetchall():
      bodies = [body for (body,) in conn.exec_driver_sql(
        "SELECT body FROM chat_messages WHERE chat_id = ? ORDER BY seq", (chat_id,))]
      conn.exec_driver_sql("UPDATE chats SET messages = ? WHERE id = ?",
                           ("[" + ", ".join(bodies) + "]", chat_id))


def _insert_bare_chat(eng, chat_id, **values):
  """A chats row as an earlier release writes it: the current ORM would also
  insert (and return) columns that release's table does not have yet."""
  row = {"id": chat_id, **values}
  with eng.begin() as conn:
    for _cid, name, kind, notnull, default, pk in conn.execute(text("PRAGMA table_info(chats)")):
      if notnull and default is None and not pk and name not in row:
        row[name] = 0 if kind.upper() in ("BOOLEAN", "INTEGER") else (
          "[]" if kind.upper() == "JSON" else "")
    conn.execute(text(
      f"INSERT INTO chats ({', '.join(row)}) VALUES ({', '.join(':' + n for n in row)})"
    ), row)


def test_previous_release_database_upgrades_to_current_orm(tmp_path):
  """The real boot order must close every ORM gap on an existing install.

  Fresh databases are insufficient evidence because ``create_all`` creates
  current tables and columns before migrations run. The frozen SQL fixture is
  the empty schema from the release immediately preceding migration 0014,
  including its already-applied ledger. Loading that artifact first makes a
  newly declared column observable unless a genuinely new migration adds it.
  """
  db_path = tmp_path / "previous-release.db"
  with sqlite3.connect(db_path) as connection:
    connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))

  eng = create_engine(f"sqlite:///{db_path}")
  before = {column["name"] for column in inspect(eng).get_columns("chat_runs")}
  assert "goal_plan_json" not in before
  assert "goal_plan_revision" not in before

  # Production creates new tables first, then upgrades existing ones. Keep the
  # test on that exact ordering: reversing it would prove a different system.
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  first_history = schema_migration_history(eng)
  run_migrations(eng)

  assert migrations.mapped_schema_gaps(eng) == []
  assert schema_migration_history(eng) == first_history
  assert [row["version"] for row in first_history] == [
    version for version, _migration in migrations._SCHEMA_MIGRATIONS
  ]
  assert "0090_goal_dependencies" in {row["version"] for row in first_history}
  assert "acquisition_id" in {c["name"] for c in inspect(eng).get_columns("agent_work_claims")}
  assert "admitted_dependency_results_json" in {
    c["name"] for c in inspect(eng).get_columns("chat_runs")
  }
  assert "goal_dependencies" in inspect(eng).get_table_names()
  assert "0091_saved_decision_cards" in {row["version"] for row in first_history}
  assert "saved_decision_cards" in inspect(eng).get_table_names()


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_transcript_rows_run_after_the_chat_note_migrations(tmp_path, monkeypatch, start):
  """The previous release ledgers 0083_swap_chat_note_sections and
  0086_drop_chat_note_backup; 0087_transcript_rows then runs alone, after
  them, and 0123 converts what that release wrote before retiring its column."""
  from app import transcript_rows

  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  note = tmp_path / "shared" / "memory" / "chats" / "kept" / "index.md"
  note.parent.mkdir(parents=True)
  note.write_text("# Kept\n\n## Digest\nshort\n\n## Summary\nfull\n", encoding="utf-8")
  db_path = tmp_path / "upgrade.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(bind=eng)
  if start == "fresh":
    with eng.begin() as conn:  # That release created its transcript column.
      conn.execute(text("ALTER TABLE chats ADD COLUMN messages JSON NOT NULL DEFAULT '[]'"))
  versions = [version for version, _migration in migrations._SCHEMA_MIGRATIONS]
  transcript_migration = versions.index("0087_transcript_rows")
  assert versions[transcript_migration - 2:transcript_migration + 1] == [
    "0083_swap_chat_note_sections", "0086_drop_chat_note_backup", "0087_transcript_rows",
  ]
  monkeypatch.setattr(migrations, "_SCHEMA_MIGRATIONS", migrations._SCHEMA_MIGRATIONS[:transcript_migration])
  run_migrations(eng)  # The previous release's ledger.
  monkeypatch.undo()
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  assert "## Summary\nshort" in note.read_text(encoding="utf-8")
  assert not (tmp_path / "backups" / "chat-notes-before-0083").exists()
  _insert_bare_chat(eng, "kept", title="Kept")
  with eng.begin() as conn:  # The previous release writes only the legacy value.
    conn.execute(text("UPDATE chats SET messages = :m WHERE id = 'kept'"),
                 {"m": json.dumps([{"role": "user", "content": "previous"}])})
  transcript_tables = [models.ChatMessage.__table__, models.ChatTranscriptDamage.__table__]
  models.Base.metadata.drop_all(bind=eng, tables=transcript_tables)  # Unknown to that release.

  models.Base.metadata.create_all(bind=eng)  # This release's boot order.
  run_migrations(eng)

  history = [row["version"] for row in schema_migration_history(eng)]
  assert history == versions
  assert migrations.mapped_schema_gaps(eng) == []
  with eng.connect() as conn:
    triggers = {name for (name,) in conn.execute(text(
      "SELECT name FROM sqlite_master WHERE type = 'trigger'"))}
    columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(chats)")}
  assert set(TRANSCRIPT_TRIGGERS) <= triggers
  assert "messages" not in columns
  with Session(eng) as db:
    assert transcript_rows.read_all(db, "kept") == [{"role": "user", "content": "previous"}]
  eng.dispose()


def test_git_app_source_migration_captures_files_and_attaches_catalog_origin(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  source_dir = data_dir / "apps" / "legacy-cards"
  source_dir.mkdir(parents=True)
  (source_dir / "settings.json").write_text("runtime", encoding="utf-8")
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'git-apps.db'}")
  models.Base.metadata.create_all(eng)
  with Session(eng) as session:
    app = models.App(
      name="Legacy Cards",
      description="",
      jsx_source="export default function App() { return <div>legacy</div> }",
      compiled_path="",
      slug="legacy-cards",
      source_dir=str(source_dir),
      # The installer persists the canonical identity key without the
      # trailing mobius.json; migration must understand that stored shape.
      manifest_url=(
        "https://raw.githubusercontent.com/acme/app-cards/main"
        "#manifest-id=legacy-cards"
      ),
    )
    session.add(app)
    session.commit()
    app_id = app.id

  migrations._require_git_app_sources(eng)
  first_head = subprocess.run(
    ["git", "-C", str(source_dir), "rev-parse", "main"],
    capture_output=True, text=True, check=True,
  ).stdout.strip()
  migrations._require_git_app_sources(eng)

  assert (source_dir / "index.jsx").read_text(encoding="utf-8").endswith(
    "<div>legacy</div> }"
  )
  assert subprocess.run(
    ["git", "-C", str(source_dir), "rev-parse", "upstream"],
    capture_output=True, text=True, check=True,
  ).stdout.strip() == first_head
  assert subprocess.run(
    ["git", "-C", str(source_dir), "remote", "get-url", "origin"],
    capture_output=True, text=True, check=True,
  ).stdout.strip() == "https://github.com/acme/app-cards.git"
  tracked = subprocess.run(
    ["git", "-C", str(source_dir), "ls-tree", "-r", "--name-only", "main"],
    capture_output=True, text=True, check=True,
  ).stdout.splitlines()
  assert "index.jsx" in tracked
  assert "settings.json" not in tracked
  with Session(eng) as session:
    migrated = session.get(models.App, app_id)
    assert migrated.source_commit == first_head
    assert migrated.upstream_commit == first_head


def test_git_app_source_migration_skips_one_damaged_repo(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  apps_dir = data_dir / "apps"
  broken_dir = apps_dir / "broken"
  healthy_dir = apps_dir / "healthy"
  broken_dir.mkdir(parents=True)
  healthy_dir.mkdir(parents=True)
  subprocess.run(
    ["git", "init", "-q", "-b", "other", str(broken_dir)], check=True,
  )
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'damaged-git-app.db'}")
  models.Base.metadata.create_all(eng)
  with Session(eng) as session:
    session.add_all([
      models.App(
        name="Broken", description="", jsx_source="broken", compiled_path="",
        slug="broken", source_dir=str(broken_dir),
      ),
      models.App(
        name="Healthy", description="", jsx_source="healthy", compiled_path="",
        slug="healthy", source_dir=str(healthy_dir),
      ),
    ])
    session.commit()

  migrations._require_git_app_sources(eng)
  migrations._require_git_app_sources(eng)

  with Session(eng) as session:
    broken = session.query(models.App).filter_by(slug="broken").one()
    healthy = session.query(models.App).filter_by(slug="healthy").one()
    assert broken.source_commit is None
    assert broken.upstream_commit is None
    assert healthy.source_commit
    assert healthy.upstream_commit == healthy.source_commit



def test_provider_admission_upgrade_preserves_legacy_uncertainty(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'provider-admission.db'}")
  models.Base.metadata.create_all(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE chat_runs DROP COLUMN provider_execution_admitted"))
    conn.execute(text(
      "INSERT INTO chat_runs (id, chat_id, status) "
      "VALUES ('legacy', 'chat', 'running')"
    ))
  migrations._add_provider_execution_admission(eng)
  migrations._add_provider_execution_admission(eng)
  with Session(eng) as session:
    assert session.get(models.ChatRun, "legacy").provider_execution_admitted is None
    fresh = models.ChatRun(id="fresh", chat_id="chat", status="running")
    session.add(fresh)
    session.commit()
    assert fresh.provider_execution_admitted is False


def test_drop_platform_restart_executions_is_idempotent(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'restart-executions.db'}")
  models.Base.metadata.create_all(eng)
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE platform_restart_executions (action_id VARCHAR(96) PRIMARY KEY)"
    ))

  migrations._drop_platform_restart_executions(eng)
  migrations._drop_platform_restart_executions(eng)

  assert "platform_restart_executions" not in inspect(eng).get_table_names()


def test_retired_goal_admission_revision_migration_stays_idempotent(tmp_path):
  # Goals no longer earn automatic turns from plan progress. The ledger entry
  # still runs on fresh and upgraded databases; it only adds the retired
  # nullable column, which no model maps any more.
  eng = create_engine(f"sqlite:///{tmp_path / 'goal-admission-revision.db'}")
  models.Base.metadata.create_all(eng)
  migrations._add_goal_plan_admission_revision(eng)
  migrations._add_goal_plan_admission_revision(eng)
  cols = {c["name"]: c for c in inspect(eng).get_columns("chat_runs")}
  assert cols["goal_plan_revision_at_admission"]["nullable"] is True
  assert (
    "goal_plan_revision_at_admission" not in models.ChatRun.__table__.columns
  )


def test_retired_progress_lease_migration_stays_idempotent(tmp_path):
  # The ledger entry still runs on fresh and upgraded databases; it only adds
  # the retired nullable column, which no model maps any more.
  eng = create_engine(f"sqlite:///{tmp_path / 'progress-lease.db'}")
  models.Base.metadata.create_all(eng)
  migrations._add_chat_run_progress_lease(eng)
  migrations._add_chat_run_progress_lease(eng)
  cols = {c["name"]: c for c in inspect(eng).get_columns("chat_runs")}
  assert cols["progress_expires_at"]["nullable"] is True
  assert "progress_expires_at" not in models.ChatRun.__table__.columns


def test_run_migrations_drops_removed_image_generation_columns(tmp_path):
  db_path = tmp_path / "legacy-image-generation.db"
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(eng)
  with eng.connect() as conn:
    conn.execute(text(
      "ALTER TABLE owner ADD COLUMN gemini_api_key_enc TEXT"
    ))
    conn.execute(text(
      "ALTER TABLE chats ADD COLUMN generated_images JSON "
      "NOT NULL DEFAULT '[]'"
    ))
    conn.commit()

  run_migrations(eng)

  inspector = inspect(eng)
  owner_columns = {column["name"] for column in inspector.get_columns("owner")}
  chat_columns = {column["name"] for column in inspector.get_columns("chats")}
  assert "gemini_api_key_enc" not in owner_columns
  assert "generated_images" not in chat_columns


def test_agent_work_claim_history_survives_owning_chat_purge(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'claim-history.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE owner (id INTEGER NOT NULL PRIMARY KEY)"
    ))
    conn.execute(text(
      "CREATE TABLE chats (id VARCHAR(64) NOT NULL PRIMARY KEY, "
      "deleted_at DATETIME NULL)"
    ))
    conn.execute(text(
      "CREATE TABLE agent_work_claims ("
      "id VARCHAR(64) NOT NULL PRIMARY KEY, owner_id INTEGER NOT NULL, "
      "work_key VARCHAR(256) NOT NULL, summary VARCHAR(500) NOT NULL, "
      "owner_chat_id VARCHAR(64) NOT NULL, owner_run_id VARCHAR(64) NOT NULL, "
      "owner_goal_id VARCHAR(64), previous_owner_chat_id VARCHAR(64), "
      "takeover_reason VARCHAR(1000), revision INTEGER NOT NULL DEFAULT '1', "
      "notification_revision INTEGER NOT NULL DEFAULT '1', "
      "claimed_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, "
      "released_at DATETIME, completed_at DATETIME, outcome VARCHAR(1000), "
      "UNIQUE (owner_id, work_key), "
      "FOREIGN KEY(owner_id) REFERENCES owner(id) ON DELETE CASCADE, "
      "FOREIGN KEY(owner_chat_id) REFERENCES chats(id) ON DELETE CASCADE)"
    ))
    conn.execute(text(
      "CREATE TABLE agent_work_interests ("
      "id VARCHAR(64) NOT NULL PRIMARY KEY, claim_id VARCHAR(64) NOT NULL, "
      "chat_id VARCHAR(64) NOT NULL, goal_id VARCHAR(64) NOT NULL, "
      "created_at DATETIME NOT NULL, resolved_at DATETIME, "
      "UNIQUE (claim_id, chat_id, goal_id), "
      "FOREIGN KEY(claim_id) REFERENCES agent_work_claims(id) ON DELETE CASCADE, "
      "FOREIGN KEY(chat_id) REFERENCES chats(id) ON DELETE CASCADE)"
    ))
    conn.execute(text("INSERT INTO owner (id) VALUES (1)"))
    conn.execute(text(
      "INSERT INTO chats (id, deleted_at) VALUES "
      "('done-chat', '2026-09-01 00:00:00'), "
      "('open-chat', '2026-09-01 00:00:00'), "
      "('follower-chat', NULL)"
    ))
    values = (
      "id, owner_id, work_key, summary, owner_chat_id, owner_run_id, "
      "revision, notification_revision, claimed_at, updated_at, completed_at"
    )
    conn.execute(text(
      f"INSERT INTO agent_work_claims ({values}) VALUES "
      "('done', 1, 'test:done', 'Done', 'done-chat', 'run-1', 1, 1, "
      "'2026-09-01', '2026-09-01', '2026-09-01'), "
      "('open', 1, 'test:open', 'Open', 'open-chat', 'run-2', 1, 1, "
      "'2026-09-01', '2026-09-01', NULL)"
    ))
    conn.execute(text(
      "INSERT INTO agent_work_interests "
      "(id, claim_id, chat_id, goal_id, created_at) VALUES "
      "('interest', 'open', 'follower-chat', 'goal-1', '2026-09-01')"
    ))

  migrations._make_agent_work_claim_history_durable(eng)
  inspector = inspect(eng)
  owner_chat = next(
    column for column in inspector.get_columns("agent_work_claims")
    if column["name"] == "owner_chat_id"
  )
  owner_chat_fk = next(
    item for item in inspector.get_foreign_keys("agent_work_claims")
    if item["constrained_columns"] == ["owner_chat_id"]
  )
  assert owner_chat["nullable"] is True
  assert owner_chat_fk["options"]["ondelete"] == "SET NULL"

  with eng.begin() as conn:
    released_at, outcome = conn.execute(text(
      "SELECT released_at, outcome FROM agent_work_claims WHERE id='open'"
    )).one()
    assert released_at is not None
    assert "deleted" in outcome
    conn.execute(text("PRAGMA foreign_keys=ON"))
    conn.execute(text("DELETE FROM chats WHERE id='done-chat'"))
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT owner_chat_id FROM agent_work_claims WHERE id='done'"
    )).scalar_one() is None
    assert conn.execute(text(
      "SELECT count(*) FROM agent_work_interests WHERE id='interest'"
    )).scalar_one() == 1


def test_attached_delegation_work_migration_is_additive_and_idempotent(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'attached-work.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE delegations (id VARCHAR(64) PRIMARY KEY)"
    ))

  migrations._add_attached_delegation_work(eng)
  migrations._add_attached_delegation_work(eng)

  inspector = inspect(eng)
  columns = {column["name"] for column in inspector.get_columns("delegations")}
  assert {
    "startup_prompt",
    "source_work_id",
    "source_work_intent",
    "source_work_context_app_id",
    "source_work_envelope",
    "source_work_status",
    "source_work_result",
    "source_work_active_chat_id",
  }.issubset(columns)
  indexes = {
    index["name"]: index for index in inspector.get_indexes("delegations")
  }
  assert indexes["ix_delegations_source_work_id"]["unique"]
  assert indexes["ix_delegations_source_work_active_chat_id"]["unique"]
  assert "ix_delegations_source_work_context_app_id" in indexes


def test_chat_wait_condition_owner_migration_is_additive_and_idempotent(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'wait-owner.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE chat_waits (id VARCHAR(64) PRIMARY KEY)"
    ))

  migrations._add_chat_wait_condition_owner(eng)
  migrations._add_chat_wait_condition_owner(eng)

  columns = {
    column["name"] for column in inspect(eng).get_columns("chat_waits")
  }
  assert "condition_owner" in columns


def test_app_badge_kind_migration_keeps_existing_counts_unread(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'badge-kind.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE app_badge_state (app_id INTEGER PRIMARY KEY, "
      "count INTEGER NOT NULL, revision INTEGER)"
    ))
    conn.execute(text("INSERT INTO app_badge_state VALUES (7, 3, 12)"))

  migrations._add_app_badge_kind(eng)
  migrations._add_app_badge_kind(eng)

  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT count, revision, kind FROM app_badge_state WHERE app_id = 7"
    )).one() == (3, 12, "unread")


def test_runtime_models_migration_starts_empty_and_preserves_rows_on_replay(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'runtime-models.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE apps (id INTEGER PRIMARY KEY)"))
    conn.execute(text("INSERT INTO apps (id) VALUES (7)"))

  migrations._add_app_runtime_models(eng)
  stored = '[{"id": "ft-existing", "label": "Existing"}]'
  with eng.begin() as conn:
    assert conn.execute(text("SELECT runtime_models FROM apps WHERE id = 7")).scalar_one() is None
    conn.execute(text("UPDATE apps SET runtime_models = :rows WHERE id = 7"), {"rows": stored})

  migrations._add_app_runtime_models(eng)
  with eng.connect() as conn:
    assert conn.execute(text("SELECT runtime_models FROM apps WHERE id = 7")).scalar_one() == stored


def test_chat_wait_condition_owner_migration_adds_nullable_column(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'wait-condition-owner.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE chat_waits DROP COLUMN condition_owner"))
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0026_chat_wait_condition_owner"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 9, 4)})

  run_migrations(eng)

  columns = {
    column["name"] for column in inspect(eng).get_columns("chat_waits")
  }
  assert "condition_owner" in columns
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT COUNT(*) FROM schema_migrations "
      "WHERE version = '0026_chat_wait_condition_owner'"
    )).scalar_one() == 1


def test_chat_app_artifact_migration_preserves_prior_preview_acknowledgement(
  tmp_path,
):
  eng = create_engine(f"sqlite:///{tmp_path / 'chat-app-artifacts.db'}")
  models.Base.metadata.create_all(eng)
  touched_at = datetime(2026, 8, 29, 12, 0, 0)
  with Session(eng) as session:
    session.add(create_chat(id="chat-a", title="Chat A"))
    session.flush()
    session.add(models.App(
      id=7,
      name="Atlas",
      description="",
      jsx_source="",
      compiled_path="/tmp/app.js",
      slug="atlas",
      source_dir="/tmp/atlas",
      chat_id="chat-a",
      created_at=touched_at,
      updated_at=touched_at,
    ))
    session.commit()
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE app_preview_state ("
      "app_id INTEGER PRIMARY KEY, seen_updated_at DATETIME NOT NULL, "
      "seen_as_final BOOLEAN NOT NULL DEFAULT 0)"
    ))
    conn.execute(text(
      "INSERT INTO app_preview_state (app_id, seen_updated_at, seen_as_final) "
      "VALUES (7, :ts, 1)"
    ), {"ts": touched_at})

  migrations._backfill_chat_app_artifacts(eng)
  migrations._backfill_chat_app_artifacts(eng)

  with eng.connect() as conn:
    rows = conn.execute(text(
      "SELECT chat_id, app_id, touched_at, seen_at FROM chat_app_artifacts"
    )).all()
  assert len(rows) == 1
  assert rows[0][0:2] == ("chat-a", 7)
  assert str(rows[0].touched_at) == str(rows[0].seen_at)


def test_run_migrations_removes_retired_job_authority_receipts(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  eng = create_engine(f"sqlite:///{tmp_path / 'job-authority.db'}")
  models.Base.metadata.create_all(eng)
  with Session(eng) as session:
    memory = models.App(
      name="Memory",
      slug="memory",
      source_dir=str(tmp_path / "apps" / "memory"),
      description="",
      jsx_source="export default () => null",
      capability_contract={
        "schema": 3,
        "data": {"shared_memory": "write"},
        "background": {
          "job": "fetch.sh",
          "mode": "scheduled",
          "agent": True,
          "authority": "scoped",
        },
      },
    )
    session.add(memory)
    session.commit()
    app_id = memory.id

  run_migrations(eng)
  run_migrations(eng)

  with Session(eng) as session:
    contract = session.get(models.App, app_id).capability_contract
  assert contract == {
    "schema": 6,
    "data": {"shared_memory": "write"},
    "background": {
      "job": "fetch.sh",
      "mode": "scheduled",
    },
    "public": {"network": []},
  }


def test_capability_schema_6_upgrade_preserves_all_accepted_fields(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'service-contract.db'}")
  models.Base.metadata.create_all(eng)
  accepted = {
    "schema": 5,
    "service": {
      "entry": "service.py",
      "access": "apps",
      "protocol": "json-v1",
    },
    "future_optional_field": {"kept": True},
  }
  with Session(eng) as session:
    app = models.App(
      name="Service app", slug="service-app", source_dir="/tmp/service-app",
      description="", jsx_source="export default () => null",
      capability_contract=accepted,
    )
    session.add(app)
    session.commit()
    app_id = app.id

  migrations._advance_app_capability_contract_schema_6(eng)
  migrations._advance_app_capability_contract_schema_6(eng)

  with Session(eng) as session:
    contract = session.get(models.App, app_id).capability_contract
  assert contract == {**accepted, "schema": 6}


def test_run_migrations_adds_manifest_url_to_existing_apps_table(tmp_path):
  db_path = tmp_path / "legacy.db"
  eng = create_engine(f"sqlite:///{db_path}")
  with eng.connect() as conn:
    conn.execute(text(
      "CREATE TABLE apps ("
      "id INTEGER PRIMARY KEY, "
      "name VARCHAR(255) NOT NULL"
      ")"
    ))
    conn.execute(text(
      "INSERT INTO apps (id, name) VALUES (1, 'Legacy icon app')"
    ))
    conn.commit()

  run_migrations(eng)
  run_migrations(eng)

  inspector = inspect(eng)
  cols = {c["name"] for c in inspector.get_columns("apps")}
  indexes = {i["name"] for i in inspector.get_indexes("apps")}

  assert "manifest_url" in cols
  assert "published_manifest_url" in cols
  assert "ix_apps_manifest_url" in indexes
  # Reversible-uninstall tombstone column is added on an existing apps table
  # (feature 110) — the path that runs on a real prod boot, not create_all.
  assert "deleted_at" in cols
  assert "system_prompt_file" in cols
  assert "icon_override_png" in cols
  assert "icon_ownership_split" in cols
  with eng.connect() as conn:
    # The historical migration remains immutable even though runtime
    # convergence no longer reads this retired marker.
    split = conn.execute(text(
      "SELECT icon_ownership_split FROM apps WHERE id = 1"
    )).scalar_one()
  assert split in (False, 0)


def test_app_identity_migration_backfills_source_and_enforces_future_writes(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  eng = create_engine(f"sqlite:///{tmp_path / 'app-identity.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps ("
      "id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512))"
    ))
    conn.execute(text(
      "INSERT INTO apps (id, name, slug, source_dir) "
      "VALUES (1, 'Canonical app', 'canonical-app', NULL)"
    ))
    conn.execute(text(
      "INSERT INTO apps (id, name, slug, source_dir) "
      "VALUES (2, 'Canonical app', NULL, NULL)"
    ))

  run_migrations(eng)
  run_migrations(eng)

  with eng.connect() as conn:
    identities = conn.execute(text(
      "SELECT slug, source_dir FROM apps ORDER BY id"
    )).all()
    indexes = {item[1] for item in conn.execute(text("PRAGMA index_list(apps)"))}
  apps_root = Path(get_settings().data_dir) / "apps"
  assert identities == [
    ("canonical-app", str(apps_root / "canonical-app")),
    ("canonical-app-2", str(apps_root / "canonical-app-2")),
  ]
  assert "ix_apps_source_dir" in indexes

  with pytest.raises(IntegrityError, match="apps require slug and source_dir"):
    with eng.begin() as conn:
      conn.execute(text(
        "UPDATE apps SET source_dir = NULL WHERE id = 1"
      ))
  with pytest.raises(IntegrityError, match="apps require slug and source_dir"):
    with eng.begin() as conn:
      conn.execute(text(
        "UPDATE apps SET slug = '' WHERE id = 1"
      ))
  with pytest.raises(IntegrityError):
    with eng.begin() as conn:
      conn.execute(text(
        "UPDATE apps SET source_dir = :source_dir WHERE id = 2"
      ), {"source_dir": str(apps_root / "canonical-app")})


def test_app_identity_migration_materializes_legacy_source_without_overwriting_draft(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  apps_root = tmp_path / "apps"
  occupied = apps_root / "legacy-app"
  occupied.mkdir(parents=True)
  (occupied / "index.jsx").write_text("// owner's newer draft", encoding="utf-8")
  stored = "export default function App() { return <main>Legacy</main> }"
  eng = create_engine(f"sqlite:///{tmp_path / 'legacy-source.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps ("
      "id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512), jsx_source TEXT)"
    ))
    conn.execute(text(
      "INSERT INTO apps (id, name, slug, source_dir, jsx_source) "
      "VALUES (7, 'Legacy app', 'legacy-app', NULL, :source)"
    ), {"source": stored})

  run_migrations(eng)
  with eng.connect() as conn:
    source_dir = Path(conn.execute(text(
      "SELECT source_dir FROM apps WHERE id = 7"
    )).scalar_one())

  assert source_dir == apps_root / "legacy-app-legacy-7"
  assert (occupied / "index.jsx").read_text(encoding="utf-8") == "// owner's newer draft"
  assert (source_dir / "index.jsx").read_text(encoding="utf-8") == stored
  assert (source_dir / ".git").is_dir()
  from app import app_git
  assert app_git.worktree_dirty(source_dir) is False

  from app import compiler

  async def fake_compile(source, *, out_path, source_path, source_root):
    assert source == stored
    assert Path(source_path) == source_dir / "index.jsx"
    assert Path(source_root) == source_dir
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text("compiled legacy app", encoding="utf-8")

  class FakeDB:
    def commit(self):
      return None

    def rollback(self):
      raise AssertionError("legacy rebuild must not roll back")

  monkeypatch.setattr(compiler, "compile_jsx", fake_compile)
  app = SimpleNamespace(
    id=7,
    source_dir=str(source_dir),
    source_commit=None,
    compiled_path=str(tmp_path / "missing-old-bundle.js"),
    jsx_source=stored,
    updated_at=None,
  )
  asyncio.run(compiler.recompile_app_bundle(FakeDB(), app, stored))
  assert Path(app.compiled_path).read_text(encoding="utf-8") == "compiled legacy app"


@pytest.mark.parametrize("occupied_nominal", [False, True])
def test_app_identity_migration_retries_after_repo_initialization_crash(
  tmp_path, monkeypatch, occupied_nominal,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  apps_root = tmp_path / "apps"
  if occupied_nominal:
    nominal = apps_root / "retry-app"
    nominal.mkdir(parents=True)
    (nominal / "index.jsx").write_text("// keep draft", encoding="utf-8")
  stored = "export default () => <main>Retry</main>"
  eng = create_engine(f"sqlite:///{tmp_path / 'retry-source.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512), jsx_source TEXT)"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES (9, 'Retry app', 'retry-app', NULL, :source)"
    ), {"source": stored})

  from app import app_git
  real_ensure_repo = app_git.ensure_repo
  failed = False

  def crash_after_repo(path):
    nonlocal failed
    real_ensure_repo(path)
    if not failed:
      failed = True
      raise OSError("simulated crash after repo initialization")

  monkeypatch.setattr(app_git, "ensure_repo", crash_after_repo)
  with pytest.raises(OSError, match="simulated crash"):
    run_migrations(eng)
  run_migrations(eng)

  with eng.connect() as conn:
    source_dir = Path(conn.execute(text(
      "SELECT source_dir FROM apps WHERE id = 9"
    )).scalar_one())
  expected = apps_root / (
    "retry-app-legacy-9" if occupied_nominal else "retry-app"
  )
  assert source_dir == expected
  assert (source_dir / "index.jsx").read_text(encoding="utf-8") == stored
  assert not (source_dir / ".mobius-identity-migration").exists()
  assert app_git.worktree_dirty(source_dir) is False
  if occupied_nominal:
    assert (apps_root / "retry-app" / "index.jsx").read_text(
      encoding="utf-8"
    ) == "// keep draft"


def test_app_identity_migration_preserves_edit_after_partial_source_write(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  apps_root = tmp_path / "apps"
  stored = "export default () => <main>Stored</main>"
  eng = create_engine(f"sqlite:///{tmp_path / 'retry-owner-edit.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512), jsx_source TEXT)"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES (17, 'Retry edit', 'retry-edit', NULL, :source)"
    ), {"source": stored})

  from app import app_git
  real_commit_local = app_git.commit_local
  failed = False

  def crash_before_commit(path, message):
    nonlocal failed
    if not failed:
      failed = True
      raise OSError("simulated crash after source write")
    return real_commit_local(path, message)

  monkeypatch.setattr(app_git, "commit_local", crash_before_commit)
  with pytest.raises(OSError, match="after source write"):
    run_migrations(eng)

  original = apps_root / "retry-edit"
  (original / "index.jsx").write_text("// owner's recovery edit", encoding="utf-8")
  run_migrations(eng)

  with eng.connect() as conn:
    assigned = Path(conn.execute(text(
      "SELECT source_dir FROM apps WHERE id = 17"
    )).scalar_one())
  assert assigned == apps_root / "retry-edit-legacy-17"
  assert (original / "index.jsx").read_text(encoding="utf-8") == (
    "// owner's recovery edit"
  )
  assert (assigned / "index.jsx").read_text(encoding="utf-8") == stored


def test_app_identity_migration_rejects_existing_resolved_aliases(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  apps_root = tmp_path / "apps"
  eng = create_engine(f"sqlite:///{tmp_path / 'resolved-aliases.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512), jsx_source TEXT)"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES "
      "(1, 'One', 'one', :direct, NULL), "
      "(2, 'Two', 'two', :alias, NULL)"
    ), {
      "direct": str(apps_root / "shared"),
      "alias": str(apps_root / ".." / "apps" / "shared"),
    })

  with pytest.raises(RuntimeError, match="resolve to the same source_dir"):
    run_migrations(eng)
  assert "0004_app_identity_required" not in {
    row["version"] for row in schema_migration_history(eng)
  }


def test_app_identity_migration_canonicalizes_one_existing_alias(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  apps_root = tmp_path / "apps"
  eng = create_engine(f"sqlite:///{tmp_path / 'canonical-alias.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512), jsx_source TEXT)"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES (1, 'One', 'one', :alias, NULL)"
    ), {"alias": str(apps_root / ".." / "apps" / "one")})

  run_migrations(eng)
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT source_dir FROM apps WHERE id = 1"
    )).scalar_one() == str((apps_root / "one").resolve())


def test_app_identity_migration_skips_symlink_loop_candidate(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  apps_root = tmp_path / "apps"
  apps_root.mkdir()
  (apps_root / "loop-app").symlink_to("loop-app")
  eng = create_engine(f"sqlite:///{tmp_path / 'symlink-loop.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512), jsx_source TEXT)"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES "
      "(19, 'Loop app', 'loop-app', NULL, 'export default () => 19')"
    ))

  run_migrations(eng)
  with eng.connect() as conn:
    assigned = Path(conn.execute(text(
      "SELECT source_dir FROM apps WHERE id = 19"
    )).scalar_one())
  assert assigned == apps_root / "loop-app-legacy-19"
  assert (assigned / "index.jsx").read_text(encoding="utf-8") == (
    "export default () => 19"
  )


def test_app_identity_migration_retries_after_pre_marker_directory_crash(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  apps_root = tmp_path / "apps"
  nominal = apps_root / "mkdir-retry"
  nominal.mkdir(parents=True)
  (nominal / "index.jsx").write_text("// occupied", encoding="utf-8")
  eng = create_engine(f"sqlite:///{tmp_path / 'mkdir-retry.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512), jsx_source TEXT)"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES (13, 'Retry', 'mkdir-retry', NULL, "
      "'export default () => 13')"
    ))

  target = apps_root / "mkdir-retry-legacy-13"
  real_mkdir = Path.mkdir
  failed = False

  def crash_after_mkdir(path, *args, **kwargs):
    nonlocal failed
    result = real_mkdir(path, *args, **kwargs)
    if Path(path) == target and not failed:
      failed = True
      raise OSError("simulated crash before marker publish")
    return result

  monkeypatch.setattr(Path, "mkdir", crash_after_mkdir)
  with pytest.raises(OSError, match="before marker"):
    run_migrations(eng)
  run_migrations(eng)
  with eng.connect() as conn:
    assert Path(conn.execute(text(
      "SELECT source_dir FROM apps WHERE id = 13"
    )).scalar_one()) == target
  assert (target / "index.jsx").read_text(encoding="utf-8") == "export default () => 13"


def test_app_identity_migration_reserves_sanitized_source_names(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  apps_root = tmp_path / "apps"
  claimed = apps_root / "a-b"
  eng = create_engine(f"sqlite:///{tmp_path / 'identity-collisions.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512), jsx_source TEXT)"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES "
      "(1, 'Existing', 'existing', :claimed, 'export default 1'), "
      "(2, 'Slash', 'a/b', NULL, 'export default 2'), "
      "(3, 'Dash', 'a-b', NULL, 'export default 2')"
    ), {"claimed": str(claimed)})

  run_migrations(eng)
  with eng.connect() as conn:
    rows = conn.execute(text(
      "SELECT id, source_dir FROM apps ORDER BY id"
    )).all()
  assert rows == [
    (1, str(claimed)),
    (2, str(apps_root / "a-b-legacy-2")),
    (3, str(apps_root / "a-b-legacy-3")),
  ]
  assert len({source for _, source in rows}) == 3


def test_app_identity_migration_reserves_names_without_stored_jsx(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  apps_root = tmp_path / "apps"
  claimed = apps_root / "same-name"
  claimed.mkdir(parents=True)
  (claimed / "draft.txt").write_text("preserve", encoding="utf-8")
  eng = create_engine(f"sqlite:///{tmp_path / 'no-jsx-identities.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512))"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES "
      "(1, 'Existing', 'existing', :claimed), "
      "(2, 'Slash', 'same/name', NULL), "
      "(3, 'Dash', 'same-name', NULL)"
    ), {"claimed": str(claimed)})

  run_migrations(eng)
  with eng.connect() as conn:
    rows = conn.execute(text(
      "SELECT id, source_dir FROM apps ORDER BY id"
    )).all()
  assert rows == [
    (1, str(claimed)),
    (2, str(apps_root / "same-name-legacy-2")),
    (3, str(apps_root / "same-name-legacy-3")),
  ]
  assert (claimed / "draft.txt").read_text(encoding="utf-8") == "preserve"


def test_app_identity_migration_rejects_symlink_escape_before_writing(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  apps_root = tmp_path / "apps"
  apps_root.mkdir()
  outside = tmp_path / "outside"
  outside.mkdir()
  (apps_root / "escaped").symlink_to(outside, target_is_directory=True)
  eng = create_engine(f"sqlite:///{tmp_path / 'symlink-identity.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512), jsx_source TEXT)"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES "
      "(21, 'Escaped', 'escaped', NULL, 'export default 21')"
    ))

  run_migrations(eng)
  with eng.connect() as conn:
    source_dir = Path(conn.execute(text(
      "SELECT source_dir FROM apps WHERE id = 21"
    )).scalar_one())
  assert source_dir == apps_root / "escaped-legacy-21"
  assert list(outside.iterdir()) == []
  assert (source_dir / "index.jsx").read_text(encoding="utf-8") == "export default 21"


@pytest.mark.parametrize("unsafe_slug", ["../../outside-apps", "/tmp/outside-apps"])
def test_app_identity_migration_never_treats_url_slug_as_a_source_path(
  tmp_path, monkeypatch, unsafe_slug,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  eng = create_engine(f"sqlite:///{tmp_path / 'unsafe-slug.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
      "slug VARCHAR(128), source_dir VARCHAR(512), jsx_source TEXT)"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES (11, 'Unsafe slug', :slug, NULL, 'export default 1')"
    ), {"slug": unsafe_slug})

  run_migrations(eng)
  with eng.connect() as conn:
    source_dir = Path(conn.execute(text(
      "SELECT source_dir FROM apps WHERE id = 11"
    )).scalar_one())
  apps_root = (tmp_path / "apps").resolve()
  assert source_dir.resolve().parent == apps_root
  assert source_dir.name and source_dir.name not in {".", ".."}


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


def test_run_migrations_adds_managed_sign_in_identity_to_existing_owner(tmp_path):
  db_path = tmp_path / "legacy-owner.db"
  eng = create_engine(f"sqlite:///{db_path}")
  with eng.connect() as conn:
    # Production migrations are gated on the pre-existing apps table.
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
    conn.execute(text(
      "CREATE TABLE owner ("
      "id INTEGER PRIMARY KEY, "
      "username VARCHAR(64) NOT NULL, "
      "password_hash VARCHAR(255) NOT NULL"
      ")"
    ))
    conn.commit()

  run_migrations(eng)
  run_migrations(eng)

  cols = {c["name"] for c in inspect(eng).get_columns("owner")}
  assert "sso_subject" in cols
  assert "sso_email" in cols


def test_run_migrations_adds_park_columns_to_existing_chat_runs(tmp_path):
  """A deployed DB has `chat_runs` WITHOUT the provider-park columns
  (design §2.4) — create_all only covers fresh installs, so the ALTER path
  must add them (idempotently) on a real boot."""
  db_path = tmp_path / "legacy-runs.db"
  eng = create_engine(f"sqlite:///{db_path}")
  with eng.connect() as conn:
    # run_migrations returns early without an `apps` table (fresh install).
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
    conn.execute(text(
      "CREATE TABLE chat_runs ("
      "id VARCHAR(64) PRIMARY KEY, "
      "chat_id VARCHAR(64) NOT NULL, "
      "status VARCHAR(16) NOT NULL DEFAULT 'running'"
      ")"
    ))
    conn.commit()

  run_migrations(eng)
  run_migrations(eng)

  inspector = inspect(eng)
  cols = {c["name"] for c in inspector.get_columns("chat_runs")}
  assert "parked_until" in cols
  assert "park_reason" in cols
  assert "restart_nonce" in cols
  assert {
    "provider_session_id",
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "reasoning_output_tokens",
    "total_tokens",
    "model_context_window",
    "usage_json",
  } <= cols


def test_run_migrations_moves_legacy_running_marker_into_chat_runs(tmp_path):
  """The authority cutover preserves an interrupted live turn before dropping
  the two legacy Chat columns, and is safe to resume after a partial boot."""
  eng = create_engine(f"sqlite:///{tmp_path / 'legacy-run-marker.db'}")
  models.Base.metadata.create_all(eng)
  started = datetime(2026, 7, 30, 23, 45, 12)
  with Session(eng) as session:
    session.add(create_chat(
      id="legacy-running",
      title="Interrupted turn",
      provider="codex",
      messages=[{"role": "user", "content": "keep this turn"}],
    ))
    session.commit()
  with eng.connect() as conn:
    conn.execute(text("ALTER TABLE chats ADD COLUMN run_status VARCHAR(16)"))
    conn.execute(text("ALTER TABLE chats ADD COLUMN run_started_at DATETIME"))
    conn.execute(text(
      "UPDATE chats SET run_status='running', "
      "run_started_at=:started WHERE id='legacy-running'"
    ), {"started": started})
    conn.commit()

  run_migrations(eng)
  run_migrations(eng)

  chat_columns = {c["name"] for c in inspect(eng).get_columns("chats")}
  assert "run_status" not in chat_columns
  assert "run_started_at" not in chat_columns
  with Session(eng) as session:
    runs = session.query(models.ChatRun).filter_by(
      chat_id="legacy-running",
    ).all()
  assert len(runs) == 1
  assert runs[0].status == "running"
  assert runs[0].provider == "codex"
  assert runs[0].started_at == started


def test_agent_lifecycle_width_migration_is_postgres_only_and_idempotent():
  legacy = [
    {"name": "activation_id", "type": String(70)},
    {"name": "parent_activation_id", "type": String(70)},
  ]
  expected = [
    "ALTER TABLE agent_lifecycle_events "
    "ALTER COLUMN activation_id TYPE VARCHAR(75)",
    "ALTER TABLE agent_lifecycle_events "
    "ALTER COLUMN parent_activation_id TYPE VARCHAR(75)",
  ]

  assert _agent_lifecycle_width_migrations("postgresql", legacy) == expected
  assert _agent_lifecycle_width_migrations("sqlite", legacy) == []
  assert _agent_lifecycle_width_migrations("postgresql", [
    {"name": "activation_id", "type": String(75)},
    {"name": "parent_activation_id", "type": String(75)},
  ]) == []


def test_run_migrations_removes_only_persisted_codex_prompt_summaries(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'lifecycle-privacy.db'}")
  models.Base.metadata.create_all(eng)
  _fill_previous_release_transcripts(eng)
  common = (
    "INSERT INTO agent_lifecycle_events ("
    "event_key, chat_id, provider, provider_agent_id, agent_id, activation_id, "
    "parent_kind, event_type, state, observed_at, time_quality, source, "
    "source_event_id, summary) VALUES ("
    ":event_key, 'chat', :provider, :provider_agent_id, :agent_id, "
    ":activation_id, 'unknown', :event_type, :state, CURRENT_TIMESTAMP, "
    "'observed', 'runner', :source_event_id, :summary)"
  )
  rows = [
    ("spawn", "codex", "agent_spawned", "running", "thread-started:child",
     "private thread preview"),
    ("resume", "codex", "agent_started", "running", "call:child:started",
     "private delegated prompt"),
    ("native", "codex", "agent_started", "running", "native-item-id",
     "/root/scout"),
    ("terminal", "codex", "agent_terminal", "done", "call:child:completed",
     "provider result summary"),
    ("claude", "claude", "agent_started", "running", "message-uuid",
     "task description"),
  ]
  with eng.connect() as conn:
    conn.execute(text(
      "INSERT INTO chats (id, title, title_locked, messages, pending_messages, "
      "uploads, provider) VALUES ('chat', 'Chat', 0, '[]', '[]', '[]', 'claude')"
    ))
    for index, (key, provider, event_type, state, source_id, summary) in enumerate(
      rows,
    ):
      conn.execute(text(common), {
        "event_key": key,
        "provider": provider,
        "provider_agent_id": f"provider-{index}",
        "agent_id": f"agent-{index}",
        "activation_id": f"activation-{index}",
        "event_type": event_type,
        "state": state,
        "source_event_id": source_id,
        "summary": summary,
      })
    conn.commit()

  run_migrations(eng)
  run_migrations(eng)

  with eng.connect() as conn:
    summaries = dict(conn.execute(text(
      "SELECT event_key, summary FROM agent_lifecycle_events ORDER BY event_key"
    )).all())
  assert summaries == {
    "claude": "task description",
    "native": None,
    "resume": None,
    "spawn": None,
    "terminal": "provider result summary",
  }


def test_run_migrations_adds_chat_auto_resume_policy(tmp_path):
  db_path = tmp_path / "legacy-chats.db"
  eng = create_engine(f"sqlite:///{db_path}")
  with eng.connect() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
    conn.execute(text(
      "CREATE TABLE chats ("
      "id VARCHAR(64) PRIMARY KEY, title VARCHAR(255), updated_at DATETIME"
      ")"
    ))
    conn.execute(text(
      "INSERT INTO chats (id, title) VALUES ('legacy', 'Legacy')"
    ))
    conn.commit()

  run_migrations(eng)
  run_migrations(eng)

  cols = {
    c["name"]: c for c in inspect(eng).get_columns("chats")
  }
  assert "auto_resume_on_limit" in cols
  assert cols["auto_resume_on_limit"]["nullable"] is False
  assert cols["auto_resume_on_limit"]["default"] is not None
  assert "auto_resume_on_restart" in cols
  assert cols["auto_resume_on_restart"]["nullable"] is False
  assert cols["auto_resume_on_restart"]["default"] is not None
  assert "system_prompt_snapshot_id" in cols
  with eng.connect() as conn:
    value = conn.execute(text(
      "SELECT auto_resume_on_limit FROM chats WHERE id = 'legacy'"
    )).scalar_one()
    conn.execute(text(
      "INSERT INTO chats (id, title) VALUES ('new-after-upgrade', 'New')"
    ))
    future_value = conn.execute(text(
      "SELECT auto_resume_on_limit FROM chats "
      "WHERE id = 'new-after-upgrade'"
    )).scalar_one()
    restart_values = conn.execute(text(
      "SELECT id, auto_resume_on_restart FROM chats ORDER BY id"
    )).all()
  assert value in (False, 0)
  assert future_value in (False, 0)
  assert all(restart in (True, 1) for _, restart in restart_values)


def test_run_migrations_preserves_existing_continuation_choices(tmp_path):
  """New defaults must not rewrite choices already stored on local installs."""
  db_path = tmp_path / "existing-continuation-policies.db"
  eng = create_engine(f"sqlite:///{db_path}")
  with eng.connect() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
    conn.execute(text(
      "CREATE TABLE chats ("
      "id VARCHAR(64) PRIMARY KEY, title VARCHAR(255), updated_at DATETIME, "
      "auto_resume_on_limit BOOLEAN NOT NULL DEFAULT TRUE, "
      "auto_resume_on_restart BOOLEAN NOT NULL DEFAULT FALSE"
      ")"
    ))
    conn.execute(text(
      "INSERT INTO chats (id, title, auto_resume_on_limit, "
      "auto_resume_on_restart) VALUES ('chosen', 'Chosen', TRUE, FALSE)"
    ))
    conn.commit()

  run_migrations(eng)

  with eng.connect() as conn:
    values = conn.execute(text(
      "SELECT auto_resume_on_limit, auto_resume_on_restart "
      "FROM chats WHERE id = 'chosen'"
    )).one()
  assert values == (1, 0)


def test_run_migrations_adds_bounded_live_assistant_snapshot(tmp_path):
  db_path = tmp_path / "legacy-live-assistant.db"
  eng = create_engine(f"sqlite:///{db_path}")
  with eng.connect() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
    conn.execute(text(
      "CREATE TABLE chats (id VARCHAR(64) PRIMARY KEY, title VARCHAR(255), "
      "updated_at DATETIME)"
    ))
    conn.commit()

  run_migrations(eng)
  run_migrations(eng)

  cols = {c["name"] for c in inspect(eng).get_columns("chats")}
  assert "live_assistant" not in cols
  assert "chat_live_assistants" in inspect(eng).get_table_names()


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


def test_run_migrations_adds_owner_auto_resume_default(tmp_path):
  db_path = tmp_path / "legacy-owner.db"
  eng = create_engine(f"sqlite:///{db_path}")
  with eng.connect() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
    conn.execute(text(
      "CREATE TABLE owner (id INTEGER PRIMARY KEY, username VARCHAR(64), "
      "hashed_password VARCHAR(255))"
    ))
    conn.execute(text(
      "INSERT INTO owner (id, username, hashed_password) "
      "VALUES (1, 'owner', 'hash')"
    ))
    conn.commit()

  run_migrations(eng)
  run_migrations(eng)

  cols = {c["name"]: c for c in inspect(eng).get_columns("owner")}
  assert "auto_resume_on_limit_default" in cols
  assert cols["auto_resume_on_limit_default"]["nullable"] is False
  # Restart continuation is always on and has no owner-default seed.
  assert "auto_resume_on_restart_default" not in cols
  with eng.connect() as conn:
    value = conn.execute(text(
      "SELECT auto_resume_on_limit_default FROM owner WHERE id = 1"
    )).scalar_one()
  assert value in (False, 0)


def test_run_migrations_adds_nullable_owner_timezone(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'owner-timezone.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
    conn.execute(text(
      "CREATE TABLE owner (id INTEGER PRIMARY KEY, username VARCHAR(64), "
      "hashed_password VARCHAR(255))"
    ))
    conn.execute(text(
      "INSERT INTO owner (id, username, hashed_password) "
      "VALUES (1, 'owner', 'hash')"
    ))

  run_migrations(eng)
  run_migrations(eng)

  cols = {c["name"]: c for c in inspect(eng).get_columns("owner")}
  assert cols["timezone"]["nullable"] is True
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT timezone FROM owner WHERE id = 1"
    )).scalar_one() is None


def test_retire_restart_resume_toggle_lifts_stranded_chats(tmp_path):
  """The one-time retirement drops the owner seed column and lifts every chat a
  prior toggle latched off, while preserving a cancelled delegation child's
  internal do-not-resurrect latch."""
  from app.schema_migrations import _retire_restart_resume_toggle

  db_path = tmp_path / "retire.db"
  eng = create_engine(f"sqlite:///{db_path}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE owner (id INTEGER PRIMARY KEY, "
      "auto_resume_on_restart_default BOOLEAN NOT NULL DEFAULT TRUE)"
    ))
    conn.execute(text(
      "CREATE TABLE chats (id VARCHAR PRIMARY KEY, "
      "auto_resume_on_restart BOOLEAN NOT NULL DEFAULT TRUE)"
    ))
    conn.execute(text(
      "CREATE TABLE delegations (id VARCHAR PRIMARY KEY, "
      "child_chat_id VARCHAR, cancelled_at DATETIME NULL)"
    ))
    conn.execute(text(
      "INSERT INTO chats (id, auto_resume_on_restart) VALUES "
      "('stranded', 0), ('kept', 1), ('cancelled-child', 0), "
      "('active-child', 0)"
    ))
    # Only a CANCELLED delegation child keeps its latch; a live delegation
    # child is lifted like any other chat.
    conn.execute(text(
      "INSERT INTO delegations (id, child_chat_id, cancelled_at) VALUES "
      "('d1', 'cancelled-child', '2026-08-01 00:00:00'), "
      "('d2', 'active-child', NULL)"
    ))

  _retire_restart_resume_toggle(eng)
  # Idempotent: the dropped seed column means a second pass is a clean no-op.
  _retire_restart_resume_toggle(eng)

  assert "auto_resume_on_restart_default" not in {
    c["name"] for c in inspect(eng).get_columns("owner")
  }
  with eng.connect() as conn:
    rows = dict(conn.execute(text(
      "SELECT id, auto_resume_on_restart FROM chats"
    )).all())
  assert rows["stranded"] in (True, 1)
  assert rows["kept"] in (True, 1)
  assert rows["active-child"] in (True, 1)
  # The cancelled delegation child keeps its internal latch.
  assert rows["cancelled-child"] in (False, 0)


def test_retire_restart_resume_toggle_retries_as_one_transaction(tmp_path):
  """A failed schema retirement must not hide a half-applied migration."""
  from app.schema_migrations import _retire_restart_resume_toggle

  eng = create_engine(f"sqlite:///{tmp_path / 'retire-retry.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE owner (id INTEGER PRIMARY KEY, "
      "auto_resume_on_restart_default BOOLEAN NOT NULL DEFAULT TRUE)"
    ))
    conn.execute(text(
      "CREATE TABLE chats (id VARCHAR PRIMARY KEY, "
      "auto_resume_on_restart BOOLEAN NOT NULL DEFAULT TRUE)"
    ))
    conn.execute(text(
      "INSERT INTO chats (id, auto_resume_on_restart) VALUES ('stranded', 0)"
    ))

  def refuse_drop(_conn, _cursor, statement, _parameters, _context, _many):
    if statement.startswith("ALTER TABLE owner DROP COLUMN"):
      raise RuntimeError("simulated locked schema")

  event.listen(eng, "before_cursor_execute", refuse_drop)
  try:
    with pytest.raises(RuntimeError, match="simulated locked schema"):
      _retire_restart_resume_toggle(eng)
  finally:
    event.remove(eng, "before_cursor_execute", refuse_drop)

  assert "auto_resume_on_restart_default" in {
    c["name"] for c in inspect(eng).get_columns("owner")
  }
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT auto_resume_on_restart FROM chats WHERE id = 'stranded'"
    )).scalar_one() in (False, 0)

  _retire_restart_resume_toggle(eng)
  assert "auto_resume_on_restart_default" not in {
    c["name"] for c in inspect(eng).get_columns("owner")
  }
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT auto_resume_on_restart FROM chats WHERE id = 'stranded'"
    )).scalar_one() in (True, 1)


def test_fresh_owner_schema_has_auto_resume_default():
  column = models.Owner.__table__.c.auto_resume_on_limit_default

  assert column.nullable is False
  assert column.default is not None
  assert column.server_default is not None
  assert str(column.server_default.arg).lower() == "false"
  # Restart continuation is always on: there is no owner-default column.
  assert not hasattr(models.Owner.__table__.c, "auto_resume_on_restart_default")


def test_agent_coordination_delivery_upgrade_backfills_next_turn(tmp_path):
  """Existing peer history remains quiet when delivery becomes explicit."""
  eng = create_engine(f"sqlite:///{tmp_path / 'peer-delivery.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE agent_coordination_messages ("
      "id VARCHAR(64) PRIMARY KEY, body TEXT NOT NULL)"
    ))
    conn.execute(text(
      "INSERT INTO agent_coordination_messages (id, body) "
      "VALUES ('old-note', 'Preserve me')"
    ))

  migrations._add_agent_coordination_delivery(eng)
  migrations._add_agent_coordination_delivery(eng)

  columns = {
    column["name"]: column
    for column in inspect(eng).get_columns("agent_coordination_messages")
  }
  assert columns["delivery"]["nullable"] is False
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT delivery FROM agent_coordination_messages "
      "WHERE id = 'old-note'"
    )).scalar_one() == "next_turn"


def test_fresh_agent_coordination_delivery_defaults_to_next_turn():
  column = models.AgentCoordinationMessage.__table__.c.delivery
  assert column.nullable is False
  assert column.default.arg == "next_turn"
  assert column.server_default.arg == "next_turn"


def test_peer_context_delivery_cursor_upgrade_preserves_existing_runs(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'peer-context-cursor.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE chat_runs (id VARCHAR(64) PRIMARY KEY)"
    ))
    conn.execute(text("INSERT INTO chat_runs (id) VALUES ('existing-run')"))

  migrations._add_peer_context_delivery_cursor(eng)
  migrations._add_peer_context_delivery_cursor(eng)

  columns = {
    column["name"]: column
    for column in inspect(eng).get_columns("chat_runs")
  }
  assert columns["peer_message_through_created_at"]["nullable"] is True
  assert columns["peer_message_through_id"]["nullable"] is True
  assert columns["peer_message_delivery_pending"]["nullable"] is True
  with eng.connect() as conn:
    row = conn.execute(text(
      "SELECT peer_message_through_created_at, peer_message_through_id, "
      "peer_message_delivery_pending "
      "FROM chat_runs WHERE id = 'existing-run'"
    )).one()
  assert tuple(row) == (None, None, None)


def test_fresh_chat_run_has_nullable_peer_context_delivery_cursor():
  columns = models.ChatRun.__table__.c
  assert columns.peer_message_through_created_at.nullable is True
  assert columns.peer_message_through_id.nullable is True
  assert columns.peer_message_delivery_pending.nullable is True


def test_activity_delivery_upgrade_preserves_existing_runs(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'activity-delivery.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE chat_runs (id VARCHAR(64) PRIMARY KEY)"
    ))
    conn.execute(text("INSERT INTO chat_runs (id) VALUES ('existing-run')"))

  migrations._add_chat_run_activity_delivery(eng)
  migrations._add_chat_run_activity_delivery(eng)

  columns = {
    column["name"]: column
    for column in inspect(eng).get_columns("chat_runs")
  }
  assert columns["activity_delivery_json"]["nullable"] is True
  with eng.connect() as conn:
    value = conn.execute(text(
      "SELECT activity_delivery_json FROM chat_runs "
      "WHERE id = 'existing-run'"
    )).scalar_one()
  assert value is None


def test_fresh_chat_run_has_nullable_activity_delivery_envelope():
  assert models.ChatRun.__table__.c.activity_delivery_json.nullable is True


def test_run_migrations_adds_read_at_and_backfills_notifications(tmp_path):
  """Pre-feature notification history must not arrive as a full unread badge.

  Old-schema notifications table (no read_at) → run_migrations adds the
  column and stamps existing rows read_at = sent_at, in one transaction.
  Idempotent across reruns.
  """
  db_path = tmp_path / "legacy-notifications.db"
  eng = create_engine(f"sqlite:///{db_path}")
  with eng.connect() as conn:
    # Production migrations are gated on the pre-existing apps table.
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
    conn.execute(text(
      "CREATE TABLE notifications ("
      "id VARCHAR(64) PRIMARY KEY, "
      "owner_id INTEGER NOT NULL, "
      "source_type VARCHAR(16) NOT NULL, "
      "title VARCHAR(256) NOT NULL, "
      "sent_at DATETIME, "
      "clicked_at DATETIME"
      ")"
    ))
    conn.execute(text(
      "INSERT INTO notifications (id, owner_id, source_type, title, sent_at) "
      "VALUES ('n-legacy', 1, 'agent', 'Old', '2026-01-02 03:04:05'), "
      "('n-legacy-2', 1, 'app', 'Older', '2026-01-01 00:00:00')"
    ))
    conn.commit()

  run_migrations(eng)
  run_migrations(eng)

  inspector = inspect(eng)
  cols = {c["name"] for c in inspector.get_columns("notifications")}
  assert "read_at" in cols
  assert "seen_at" in cols
  with eng.connect() as conn:
    history = conn.execute(text(
      "SELECT id, source_type, title, sent_at, read_at, seen_at "
      "FROM notifications ORDER BY id"
    )).all()
  assert [(row.id, row.source_type, row.title, str(row.sent_at), str(row.read_at), str(row.seen_at))
          for row in history] == [
    ("n-legacy", "agent", "Old", "2026-01-02 03:04:05", "2026-01-02 03:04:05", "2026-01-02 03:04:05"),
    ("n-legacy-2", "app", "Older", "2026-01-01 00:00:00", "2026-01-01 00:00:00", "2026-01-01 00:00:00"),
  ]
def test_owner_block_projection_upgrades_existing_chats_idempotently(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'owner-block.db'}")
  models.Base.metadata.create_all(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE chats DROP COLUMN owner_block_run_id"))
    conn.execute(text("ALTER TABLE chats DROP COLUMN owner_requests_version"))
    conn.execute(text("ALTER TABLE saved_secure_inputs DROP COLUMN settlement_json"))
  migrations._add_owner_block_projection(eng)
  migrations._add_owner_block_projection(eng)
  columns = {column["name"] for column in inspect(eng).get_columns("chats")}
  assert {"owner_block_run_id", "owner_requests_version"} <= columns
  receipt_columns = {column["name"] for column in inspect(eng).get_columns("saved_secure_inputs")}
  assert "settlement_json" in receipt_columns


def test_run_migrations_records_an_inspectable_append_only_history(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'migration-ledger.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps ("
      "id INTEGER PRIMARY KEY, name VARCHAR(255), slug VARCHAR(128), "
      "token_nonce VARCHAR(32), capability_contract JSON"
      ")"
    ))

  run_migrations(eng)
  first = schema_migration_history(eng)
  run_migrations(eng)
  second = schema_migration_history(eng)

  assert [row["version"] for row in first] == [
    "0001_legacy_schema_convergence",
    "0002_chat_run_goal_objective",
    "0003_chat_run_root_identity",
    "0004_app_identity_required",
    "0005_connectors",
    "0006_connector_capability_identity",
    "0007_chat_has_messages",
    "0008_chat_search_documents",
    "0009_app_connections_manage",
    "0010_chat_pending_question_id",
    "0011_delegation_parent_wake",
    "0012_connector_oauth_gcloud",
    "0013_app_hosted_publication",
    "0014_chat_run_goal_plan",
    "0015_chat_run_goal_identity",
    "0016_app_connect_manage",
    "0017_retire_restart_resume_toggle",
    "0018_explicit_legacy_chat_models",
    "0019_chat_active_assistant_identity",
    "0020_app_project_templates",
    "0021_project_chat_collection",
    "0022_project_artifacts",
    "0023_project_color",
    "0024_chat_goal_dismissal",
    "0025_attached_delegation_work",
    "0026_chat_wait_condition_owner",
    "0027_chat_run_goal_identity_index",
    "0028_agent_coordination_rooms",
    "0029_agent_coordination_send_identity",
    "0030_agent_coordination_send_target",
    "0031_chat_retention_orphan_repair",
    "0032_owner_auth_mode",
    "0033_shared_app_retention",
    "0034_shared_app_path_state",
    "0035_project_artifact_drawer_state",
    "0036_chat_app_artifacts",
    "0037_explicit_active_chat_models",
    "0038_repair_active_chat_model_gaps",
    "0039_agent_work_claim_history",
    "0040_provider_execution_admission",
    "0041_app_runtime_revision",
    "0042_linked_app_project_runtime",
    "0043_agent_coordination_delivery",
    "0044_peer_context_delivery_cursor",
    "0045_chat_live_assistants",
    "0046_chat_run_activity_delivery",
    "0047_chat_activity_positions",
    "0048_delegation_result_incorporation",
    "0048_typed_platform_activation_waits",
    "0049_autopilot_blocked_at",
    "0050_chat_run_update_stream",
    "0051_materialize_legacy_projects",
    "0052_compatibility_cutover_data",
    "0053_app_capability_contract_schema_6",
    "0054_retired_app_identities",
    "0055_declarative_project_artifacts",
    "0056_model_selection_ids",
    "0057_detach_retired_gauntlet_history",
    "0058_stable_app_package_identities",
    "0059_app_service_aliases",
    "0060_drop_platform_restart_executions",
    "0061_goal_plan_admission_revision",
    "0062_chat_run_progress_lease",
    "0063_durable_goal_records",
    "0063_chat_run_continuation_control",
    "0064_require_git_app_sources",
    "0064_chat_continuity_journal",
    "0065_run_delivered_input_boundary",
    "0066_retire_chat_continuity_journal",
    "0067_chat_drawer_covering_index",
    "0068_rename_inkling_to_evolve",
    "0069_chat_pending_queue_index",
    "0070_delegation_goal_task",
    "0071_delegation_result_identity",
    "0072_owner_timezone",
    "0073_schedule_provenance",
    "0074_chat_owned_delegations",
    "0075_notification_seen_at",
    "0076_legacy_helper_interruption",
    "0077_chat_archive",
    "0077_note_recovery_attempted",
    "0078_browser_access_tables",
    "0079_chat_run_browser_lineage",
    "0080_embed_browser_lineage",
    "0078_agent_write_journal",
    "0081_browser_account_grants",
    "0081_goal_hold",
    "0082_run_owner_input_at",
    "0082_drop_agent_write_journal",
    "0083_retire_quiet_write_sessions",
    "0084_chat_media_directory",
    "0085_app_shell_shortcuts",
    "0083_swap_chat_note_sections",
    "0086_drop_chat_note_backup",
    "0087_transcript_rows",
    "0088_chat_compaction_drafts",
    "0086_goal_execution_identity",
    "0089_wait_result_receipts",
    "0090_goal_dependencies",
    "0091_saved_decision_cards",
    "0092_transfer_notice_revision",
    "0093_pending_goal_dependency_indexes",
    "0094_retire_legacy_claim_notice_carriers",
    "0095_unique_live_claim_follows",
    "0096_app_accepted_consent",
    "0097_core_contribution_review_runs",
    "0098_run_end_reason",
    "0099_app_chat_scope_starts",
    "0100_chat_branch_origin",
    "0101_claim_revocation_outbox",
    "0102_work_claim_text",
    "0103_shared_peer_note_bodies",
    "0104_claude_session_costs",
    "0105_autopilot_push_mode",
    "0106_browser_grant_full_access",
    "0107_app_install_id",
    "0108_chat_pending_revision",
    "0109_channel_feeds",
    "0110_schedule_state_out_of_app_data",
    "0111_project_trust_and_repository",
    "0112_project_change_base_revision",
    "0113_live_copy_columns",
    "0114_autopilot_owner_choices",
    "0115_owner_block_projection",
    "0116_chat_embed_member_grants",
    "0117_chat_agent_access",
    "0118_claim_work_report",
    "0120_seed_historical_session_links",
    "0121_chat_unsnapshotted_prompt_index",
    "0122_embed_delegation_lineage",
    "0123_app_chat_list_covering_index",
    "0123_retire_transcript_mirror",
    "0124_received_invite_remote_project",
    "0125_project_member_relay",
    "0126_delegation_stop_boundary",
    "0127_delegation_stop_resume",
    "0128_text_sessions",
    "0129_one_member_role",
    "0130_peer_note_project_audience",
    "0131_chat_run_end_index",
    "0132_owner_input_muted_revision",
    "0133_owner_block_site",
    "0134_close_legacy_owner_cards",
    "0122_chat_run_lifecycle_snapshot_index",
    "0135_app_badge_kind",
    "0136_app_runtime_models",
    "0138_app_source_reviews",
    "0137_bound_remote_project_access",
    "0140_bind_agent_relay_grants_to_invites",
    "0139_retire_saved_copy_sessions",
    "0141_credits_stable_installations",
    "0142_retire_standing_pull_grants",
    "0142_project_invite_kind",
    "0143_project_change_authors",
    "0144_chat_room_start",
    "0145_goal_room_texts",
    "0146_chat_run_room",
  ]
  assert second == first


def test_one_member_role_moves_viewers_editors_and_open_invites_to_maintainer(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'one-role.db'}")
  migrations._one_member_role(eng)  # no project tables yet: nothing to do
  with eng.begin() as conn:
    for table in ("project_members", "project_invites"):
      conn.execute(text(f"CREATE TABLE {table} (id VARCHAR(8) PRIMARY KEY, role VARCHAR(16))"))
      conn.execute(text(
        f"INSERT INTO {table} (id, role) VALUES "
        "('v', 'viewer'), ('e', 'editor'), ('m', 'maintainer')"
      ))
  migrations._one_member_role(eng)
  migrations._one_member_role(eng)
  with eng.connect() as conn:
    for table in ("project_members", "project_invites"):
      roles = conn.execute(text(f"SELECT role FROM {table}")).scalars().all()
      assert roles == ["maintainer"] * 3


def test_chats_already_in_a_shared_projects_room_keep_where_their_agent_began(tmp_path, monkeypatch):
  """Only where that is certain. Counting too few messages as unseen would let
  a later handover carry them into the room."""
  from app import project_agent_access
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  hour = timedelta(hours=1)
  shared = datetime(2026, 12, 1, 9)
  eng = create_engine(f"sqlite:///{tmp_path / 'rooms.db'}")
  models.Base.metadata.create_all(eng)

  def talk(db, chat_id, project, runs, *, room=None, copied=0):
    """``copied`` rows, then a question and a reply at each hour of ``runs``
    since the share; its room was made in the run at ``room``."""
    messages = [
      {"id": f"copy-{n}", "role": role, "content": "x", "ts": n}
      for n, role in enumerate(["user", "assistant"] * (copied // 2))
    ]
    for at in runs:
      started = shared + at * hour
      ts = int(started.replace(tzinfo=UTC).timestamp() * 1000)
      db.add(models.ChatRun(id=f"{chat_id}{at}", chat_id=chat_id, started_at=started))
      messages += [
        {"id": f"q{at}", "role": "user", "content": "x", "ts": ts},
        {"id": f"{chat_id}{at}", "role": "assistant", "content": "x", "ts": ts + 1},
      ]
    db.add(create_chat(id=chat_id, title="c", project_id=project, messages=messages))
    if room is not None:
      folder = tmp_path / "chats" / chat_id / "agent-rooms"
      folder.mkdir(parents=True)
      made = (shared + room * hour).replace(tzinfo=UTC).timestamp() + 5
      os.utime(folder, (made, made))

  with Session(eng) as db:
    for project, trusted, left in (("shared", None, None), ("private", 9, 8), ("again", 20, None)):
      db.add(models.Project(
        id=project, name=project, project_type="blank", root_path=project,
        trusted_at=trusted and shared + trusted * hour,
      ))
      db.add(models.ProjectMember(
        id=f"m-{project}", project_id=project, display_name="Sam", role="maintainer",
        joined_at=shared + (30 if project == "again" else 0) * hour, revoked_at=left and shared + left * hour,
      ))
    talk(db, "went-on", "shared", [-2, 21, 22], room=21)
    talk(db, "begun-there", "shared", [21, 22], room=21)
    talk(db, "no-turn-since", "shared", [-2])
    # Written outside the project since it was shared, then added to it.
    talk(db, "added", "shared", [21, 22])
    talk(db, "added-and-used", "shared", [21, 22, 23], room=23)
    talk(db, "branch", "shared", [21, 22], room=21, copied=2)
    # Its room may be from another project that the owner trusted since.
    talk(db, "moved", "shared", [3, 21], room=3)
    # Its room is from before the project was shared again.
    talk(db, "older-share", "again", [1, 31], room=1)
    talk(db, "trusted", "private", [1, 10], room=1)
    db.commit()
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE chats DROP COLUMN room_start"))
  migrations._add_chat_room_start(eng)
  migrations._add_chat_room_start(eng)
  with Session(eng) as db:
    unseen = {
      chat.id: project_agent_access.unseen_messages(db, chat, 100) for chat in db.query(models.Chat)
    }
  everything = 100
  assert unseen == {
    "went-on": 2, "begun-there": 0, "no-turn-since": everything, "added": everything, "added-and-used": 4,
    "branch": 2, "moved": everything, "older-share": everything, "trusted": 0,
  }


def test_app_sources_of_projects_ever_shared_start_out_needing_review(tmp_path, monkeypatch):
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  eng = create_engine(f"sqlite:///{tmp_path / 'source-reviews.db'}")
  migrations._add_app_source_reviews(eng)  # no project tables yet: nothing to do
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE projects (id VARCHAR(8) PRIMARY KEY, root_path VARCHAR(512))"))
    conn.execute(text("CREATE TABLE project_members (id VARCHAR(8) PRIMARY KEY, project_id VARCHAR(8))"))
    conn.execute(text(
      "INSERT INTO projects (id, root_path) VALUES ('left', 'apps/clock'), "
      f"('absolute', '{tmp_path}/apps/notes'), ('private', 'apps/timer'), ('folder', 'projects/plain')"
    ))
    conn.execute(text(
      "INSERT INTO project_members (id, project_id) VALUES ('a', 'left'), ('b', 'left'), "
      "('c', 'absolute'), ('d', 'folder')"
    ))
  migrations._add_app_source_reviews(eng)
  migrations._add_app_source_reviews(eng)
  with eng.connect() as conn:
    sources = conn.execute(text("SELECT source_dir FROM app_source_reviews ORDER BY source_dir")).scalars().all()
  assert sources == [str(tmp_path.resolve() / "apps" / name) for name in ("clock", "notes")]


def test_peer_note_project_audience_is_added_once_and_older_notes_keep_none(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'audience.db'}")
  migrations._add_peer_note_project_audience(eng)  # no table yet: nothing to do
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE agent_coordination_messages (id VARCHAR(64) PRIMARY KEY)"))
    conn.execute(text("INSERT INTO agent_coordination_messages (id) VALUES ('old')"))
  migrations._add_peer_note_project_audience(eng)
  migrations._add_peer_note_project_audience(eng)
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT audience_project_id FROM agent_coordination_messages"
    )).scalars().all() == [None]


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_delegation_stop_boundary_exists_after_fresh_and_frozen_upgrade(tmp_path, start):
  """A helper recorded before Stop boundaries existed has none: nothing fences it."""
  db_path = tmp_path / "stop-boundary-boot.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
    before = create_engine(f"sqlite:///{db_path}")
    assert "stop_boundary_run_id" not in {
      column["name"] for column in inspect(before).get_columns("delegations")
    }
    before.dispose()
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  migrations._add_delegation_stop_boundary(eng)  # Idempotent on a crash retry.
  migrations._add_delegation_stop_resume(eng)

  assert {"0126_delegation_stop_boundary", "0127_delegation_stop_resume"} <= {
    row["version"] for row in schema_migration_history(eng)
  }
  assert migrations.mapped_schema_gaps(eng) == []
  columns = {
    column["name"]: column for column in inspect(eng).get_columns("delegations")
  }
  for name in ("stop_boundary_run_id", "stop_resume_question_id"):
    assert columns[name]["nullable"] is True
    assert columns[name]["default"] is None
  eng.dispose()


def _insert_bare_apps(eng, ids):
  """App rows as a release without ``install_id`` writes them: every column it
  requires filled, the installation left to the migration."""
  with eng.begin() as conn:
    columns = conn.execute(text("PRAGMA table_info(apps)")).all()
    for app_id in ids:
      row = {"id": app_id, "slug": f"app-{app_id}", "source_dir": f"/data/apps/app-{app_id}", "name": f"App {app_id}"}
      for _cid, name, kind, notnull, default, pk in columns:
        if notnull and default is None and not pk and name not in row:
          row[name] = 0 if kind.upper() in ("BOOLEAN", "INTEGER") else ""
      names = ", ".join(row)
      conn.execute(text(f"INSERT INTO apps ({names}) VALUES ({', '.join(':' + n for n in row)})"), row)


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_app_install_ids_are_backfilled_distinct_and_never_change(tmp_path, monkeypatch, start):
  """Every app row gets its own installation id, once: a retry fills only
  rows still without one, and a row created afterwards gets its own."""
  db_path = tmp_path / "install-id.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
  eng = create_engine(f"sqlite:///{db_path}")
  previous = len(_migration_versions_before("0107_app_install_id"))
  if start == "schema_0013":
    models.Base.metadata.create_all(bind=eng)
    monkeypatch.setattr(migrations, "_SCHEMA_MIGRATIONS", migrations._SCHEMA_MIGRATIONS[:previous])
    run_migrations(eng)  # The previous release's ledger, then its apps.
    monkeypatch.undo()
    assert "install_id" not in {c["name"] for c in inspect(eng).get_columns("apps")}
    _insert_bare_apps(eng, [1, 2, 3])
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  if start == "fresh":
    with eng.begin() as conn:
      conn.execute(text("UPDATE apps SET install_id = NULL"))
    _insert_bare_apps(eng, [1, 2, 3])
    migrations._add_app_install_ids(eng)

  assert "0107_app_install_id" in {row["version"] for row in schema_migration_history(eng)}
  assert migrations.mapped_schema_gaps(eng) == []
  with eng.connect() as conn:
    first = dict(conn.execute(text("SELECT id, install_id FROM apps")).all())
  assert sorted(first) == [1, 2, 3] and len(set(first.values())) == 3
  assert all(isinstance(value, str) and len(value) == 32 for value in first.values())
  migrations._add_app_install_ids(eng)  # A crash retry changes nothing.
  with Session(eng) as db:
    later = models.App(name="Later", slug="later", source_dir="/data/apps/later")
    db.add(later)
    db.commit()
    later_install = later.install_id
  with eng.connect() as conn:
    after = dict(conn.execute(text("SELECT id, install_id FROM apps")).all())
  assert {app_id: after[app_id] for app_id in first} == first
  assert later_install and later_install not in first.values()
  with pytest.raises(IntegrityError):
    with eng.begin() as conn:
      conn.execute(text("UPDATE apps SET install_id = :taken WHERE id = 2"), {"taken": first[1]})
  eng.dispose()


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_chat_pending_revision_starts_at_zero_after_fresh_and_frozen_upgrade(
  tmp_path, monkeypatch, start,
):
  """Every chat, one written before the column existed included, starts its
  queue revision at 0; a crash retry of the migration changes nothing."""
  db_path = tmp_path / "pending-revision.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(bind=eng)
  if start == "schema_0013":
    previous = len(_migration_versions_before("0108_chat_pending_revision"))
    monkeypatch.setattr(migrations, "_SCHEMA_MIGRATIONS", migrations._SCHEMA_MIGRATIONS[:previous])
    run_migrations(eng)  # The previous release's ledger.
    monkeypatch.undo()
    assert "pending_revision" not in {c["name"] for c in inspect(eng).get_columns("chats")}
    _insert_bare_chat(eng, "earlier", title="Earlier", pending_messages='[{"cid": "q"}]')
  run_migrations(eng)
  migrations._add_chat_pending_revision(eng)  # Idempotent on a crash retry.

  assert "0108_chat_pending_revision" in {
    row["version"] for row in schema_migration_history(eng)
  }
  assert migrations.mapped_schema_gaps(eng) == []
  with Session(eng) as db:
    db.add(create_chat(id="later", title="Later"))
    db.commit()
    revisions = {chat.id: chat.pending_revision for chat in db.query(models.Chat)}
  assert set(revisions.values()) == {0}
  assert ("earlier" in revisions) is (start == "schema_0013")
  eng.dispose()


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_autopilot_push_mode_exists_after_fresh_and_frozen_upgrade(tmp_path, start):
  """A follow-up grant stamped before ask-before-push existed keeps pushing by itself."""
  db_path = tmp_path / "push-mode-boot.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
      connection.execute(
        "INSERT INTO contribution_autopilot "
        "(app_id, record_id, enabled, state, rounds_used, max_rounds, consecutive_failures) "
        "VALUES (1, 'sent-earlier', 1, 'idle', 0, 5, 0)"
      )
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  migrations._add_autopilot_push_mode(eng)  # Idempotent on a crash retry.

  assert "0105_autopilot_push_mode" in {
    row["version"] for row in schema_migration_history(eng)
  }
  assert migrations.mapped_schema_gaps(eng) == []
  with eng.begin() as conn:
    conn.execute(text(
      "INSERT INTO contribution_autopilot "
      "(app_id, record_id, enabled, state, rounds_used, max_rounds, consecutive_failures) "
      "VALUES (1, 'sent-now', 1, 'idle', 0, 5, 0)"
    ))
    modes = dict(conn.execute(text(
      "SELECT record_id, push_mode FROM contribution_autopilot"
    )).all())
  assert set(modes.values()) == {"auto"}
  assert ("sent-earlier" in modes) is (start == "schema_0013")
  eng.dispose()


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_autopilot_owner_choices_exist_after_fresh_and_frozen_upgrade(tmp_path, start):
  """A grant stamped before hand-backs carried choices starts with no owner picks."""
  db_path = tmp_path / "owner-choices-boot.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
      connection.execute(
        "INSERT INTO contribution_autopilot "
        "(app_id, record_id, enabled, state, rounds_used, max_rounds, consecutive_failures) "
        "VALUES (1, 'sent-earlier', 1, 'idle', 0, 5, 0)"
      )
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  migrations._add_autopilot_owner_choices(eng)  # Idempotent on a crash retry.

  assert "0114_autopilot_owner_choices" in {
    row["version"] for row in schema_migration_history(eng)
  }
  assert migrations.mapped_schema_gaps(eng) == []
  with eng.begin() as conn:
    conn.execute(text(
      "INSERT INTO contribution_autopilot "
      "(app_id, record_id, enabled, state, rounds_used, max_rounds, consecutive_failures) "
      "VALUES (1, 'sent-now', 1, 'idle', 0, 5, 0)"
    ))
    picks = dict(conn.execute(text(
      "SELECT record_id, owner_choices_json FROM contribution_autopilot"
    )).all())
  assert set(picks.values()) == {None}
  assert ("sent-earlier" in picks) is (start == "schema_0013")
  eng.dispose()


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_app_chat_list_index_covers_the_list_after_fresh_and_frozen_upgrade(
  tmp_path, start,
):
  """An app's chat list reads only the index, never a chat row's transcript."""
  db_path = tmp_path / "app-chat-list-index.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  migrations._add_app_chat_list_covering_index(eng)  # Idempotent on a crash retry.

  assert "0123_app_chat_list_covering_index" in {
    row["version"] for row in schema_migration_history(eng)
  }
  assert migrations.mapped_schema_gaps(eng) == []
  with eng.connect() as conn:
    plan = conn.execute(text(
      "EXPLAIN QUERY PLAN SELECT id, title, title_locked, created_by_app_id, "
      "created_at, updated_at, activity_at, has_messages, pending_question_id, "
      "provider, agent_settings_json, agent_access FROM chats "
      "WHERE created_by_app_id = 7 AND deleted_at IS NULL"
    )).all()
  assert any("COVERING INDEX ix_chats_app_list" in row[-1] for row in plan), plan
  eng.dispose()


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_retired_live_copies_stay_for_the_previous_release_after_upgrade(
  tmp_path, monkeypatch, start,
):
  """The previous release still maps the live copies' tables and the
  invitation's ``live_copy`` flag, and refuses to serve without them. This
  release no longer maps them but must leave them, rows and all, so the
  owner can roll back; its own writes still fill the flag's default."""
  db_path = tmp_path / "live-copies-boot.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(bind=eng)
  # The previous release's ledger ends before 0125; its 0113 adds the flag.
  previous = len(_migration_versions_before("0125_project_member_relay"))
  monkeypatch.setattr(migrations, "_SCHEMA_MIGRATIONS", migrations._SCHEMA_MIGRATIONS[:previous])
  run_migrations(eng)
  monkeypatch.undo()
  with eng.begin() as conn:  # What the previous release's create_all made.
    conn.execute(text(
      "CREATE TABLE project_live_copies (project_id VARCHAR(64) PRIMARY KEY "
      "REFERENCES projects (id) ON DELETE CASCADE, invite_id VARCHAR(64), "
      "from_handle VARCHAR(32) NOT NULL, remote_host VARCHAR(253) NOT NULL, "
      "remote_project_id VARCHAR(64) NOT NULL, cursor INTEGER, state VARCHAR(16) NOT NULL, "
      "detail VARCHAR(300), last_synced_at DATETIME, created_at DATETIME NOT NULL)"
    ))
    conn.execute(text(
      "CREATE TABLE project_live_copy_files (project_id VARCHAR(64) NOT NULL "
      "REFERENCES project_live_copies (project_id) ON DELETE CASCADE, "
      "path VARCHAR(2048) NOT NULL, revision VARCHAR(64) NOT NULL, PRIMARY KEY (project_id, path))"
    ))
    conn.execute(text(
      "INSERT INTO project_live_copies (project_id, from_handle, remote_host, remote_project_id, "
      "state, created_at) VALUES ('copy', 'ana', 'ana.example', 'garden', 'syncing', '2026-01-01')"
    ))
    conn.execute(text(
      "INSERT INTO project_live_copy_files (project_id, path, revision) VALUES ('copy', 'a.txt', :r)"
    ), {"r": "0" * 64})

  models.Base.metadata.create_all(bind=eng)  # This release's next boot.
  run_migrations(eng)

  assert migrations.mapped_schema_gaps(eng) == []
  assert {"project_live_copies", "project_live_copy_files"} <= set(inspect(eng).get_table_names())
  assert "live_copy" in {c["name"] for c in inspect(eng).get_columns("received_project_invites")}
  with eng.begin() as conn:
    assert conn.execute(text("SELECT count(*) FROM project_live_copy_files")).scalar() == 1
    conn.execute(text(
      "INSERT INTO received_project_invites (id, delivery_key, from_handle, from_host, "
      "project_name, role, received_at, expires_at, status) VALUES ('new', 'k', 'ana', "
      "'ana.example', 'Garden', 'editor', '2026-01-01', '2026-02-01', 'pending')"
    ))
    assert conn.execute(text(
      "SELECT live_copy FROM received_project_invites WHERE id = 'new'"
    )).scalar() == 0
  eng.dispose()


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_app_chat_scope_starts_exist_after_fresh_and_frozen_upgrade(tmp_path, start):
  db_path = tmp_path / "scope-starts-boot.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  migrations._add_app_chat_scope_starts(eng)  # Idempotent on a crash retry.

  assert "0099_app_chat_scope_starts" in {
    row["version"] for row in schema_migration_history(eng)
  }
  assert migrations.mapped_schema_gaps(eng) == []
  # Every binding names a chat or a cancellation; admission excludes the latter.
  for columns, values in (
    ("app_id, scope, created_at", "1, 'neither', '2026-10-01 12:00:00'"),
    ("app_id, scope, chat_id, cancelled_at, admitted_at, created_at",
     "1, 'both', 'c', '2026-10-01', '2026-10-01', '2026-10-01'"),
  ):
    with pytest.raises(IntegrityError):
      with eng.begin() as conn:
        conn.execute(text(
          f"INSERT INTO app_chat_scope_starts ({columns}) VALUES ({values})"
        ))
  eng.dispose()


def test_notification_seen_migration_preserves_current_unread_history(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'notification-seen.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE notifications (id VARCHAR(64) PRIMARY KEY, sent_at DATETIME, "
      "read_at DATETIME NULL)"
    ))
    conn.execute(text(
      "INSERT INTO notifications (id, sent_at, read_at) VALUES "
      "('unread', '2026-09-30 09:00:00', NULL), "
      "('read', '2026-09-30 08:00:00', '2026-09-30 08:15:00')"
    ))
  migrations._add_notification_seen_at(eng)
  migrations._add_notification_seen_at(eng)
  with eng.connect() as conn:
    rows = conn.execute(text(
      "SELECT id, sent_at, read_at, seen_at FROM notifications ORDER BY id"
    )).all()
  assert [(r.id, str(r.read_at), str(r.seen_at)) for r in rows] == [
    ("read", "2026-09-30 08:15:00", "2026-09-30 08:00:00"),
    ("unread", "None", "2026-09-30 09:00:00"),
  ]


def test_chat_retention_repair_reclaims_broken_workflow_graph(
  tmp_path, monkeypatch,
):
  """0031 repairs old hard-purges and preserves unrelated durable state."""
  data_dir = tmp_path / "data"
  monkeypatch.setattr(get_settings(), "data_dir", str(data_dir))
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'retention-orphans.db'}")
  models.Base.metadata.create_all(eng)
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE gauntlet_runs ("
      "id VARCHAR(64) PRIMARY KEY, app_id INTEGER NOT NULL REFERENCES apps(id), "
      "parent_chat_id VARCHAR(64) NOT NULL REFERENCES chats(id))"
    ))
    conn.execute(text(
      "CREATE TABLE gauntlet_tasks ("
      "id VARCHAR(64) PRIMARY KEY, "
      "gauntlet_run_id VARCHAR(64) NOT NULL REFERENCES gauntlet_runs(id), "
      "delegation_id VARCHAR(64) NULL REFERENCES delegations(id))"
    ))

  controller_id = "missing-controller"
  child_id = "orphan-child"
  nested_id = "orphan-nested"
  survivor_id = "survivor"
  source_dir = data_dir / "apps" / "repair"
  source_dir.mkdir(parents=True)
  app = models.App(
    name="Repair", slug="repair", source_dir=str(source_dir),
  )
  # A previous-release retention fixture: a chats row only, with no rows.
  controller = models.Chat(
    id=controller_id, title="Controller", provider="codex",
  )
  child = models.Chat(
    id=child_id, title="Child", provider="codex",
  )
  nested = models.Chat(
    id=nested_id, title="Nested", provider="codex",
  )
  survivor = models.Chat(
    id=survivor_id, title="Survivor", provider="codex",
  )
  missing_run = models.ChatRun(
    id="missing-run", root_run_id="missing-run", chat_id=survivor_id,
    status="completed", provider="codex",
  )
  valid_run = models.ChatRun(
    id="valid-run", root_run_id="valid-run", chat_id=survivor_id,
    status="completed", provider="codex",
  )
  with Session(eng) as session:
    session.add_all((app, controller, child, nested, survivor))
    session.flush()
    session.add_all((
      models.Delegation(
        id="orphan-delegation", app_id=app.id,
        parent_chat_id=controller.id, parent_root_run_id="controller-run",
        task_key="critic", child_chat_id=child.id, provider="codex",
        scope="read", cwd="/data/platform", prompt_sha256="b" * 64,
      ),
      models.Delegation(
        id="nested-delegation", app_id=app.id,
        parent_chat_id=child.id, parent_root_run_id="child-run",
        task_key="nested", child_chat_id=nested.id, provider="codex",
        scope="read", cwd="/data/platform", prompt_sha256="c" * 64,
      ),
      models.ContributionAutopilot(
        app_id=app.id, record_id="dangling", followup_chat_id=controller.id,
      ),
      models.ContributionAutopilot(
        app_id=app.id, record_id="valid", followup_chat_id=survivor.id,
      ),
      missing_run,
      valid_run,
    ))
    session.flush()
    session.execute(text(
      "INSERT INTO gauntlet_runs (id, app_id, parent_chat_id) "
      "VALUES ('orphan-gauntlet', :app_id, :chat_id)"
    ), {"app_id": app.id, "chat_id": controller.id})
    session.execute(text(
      "INSERT INTO gauntlet_tasks (id, gauntlet_run_id, delegation_id) "
      "VALUES ('orphan-task', 'orphan-gauntlet', 'orphan-delegation')"
    ))
    for key, run_id in (("orphan-event", "missing-run"),
                        ("valid-event", "valid-run")):
      session.add(models.AgentLifecycleEvent(
        event_key=key, chat_id=survivor.id, chat_run_id=run_id,
        provider="codex", provider_agent_id=key, agent_id=key,
        activation_id=f"activation-{key}", parent_kind="unknown",
        event_type="agent_terminal", state="done", time_quality="observed",
        source="runner",
      ))
    session.commit()

  for chat_id in (child_id, nested_id, survivor_id):
    path = data_dir / "chats" / chat_id
    path.mkdir(parents=True)
    (path / "marker").write_text("derived", encoding="utf-8")

  # Reproduce the pre-retention-fix state: raw hard deletes bypassed the graph
  # and lifecycle cleanup while SQLite foreign-key enforcement was absent.
  with eng.begin() as conn:
    conn.execute(text("DELETE FROM chats WHERE id = 'missing-controller'"))
    conn.execute(text("DELETE FROM chat_runs WHERE id = 'missing-run'"))

  run_migrations(eng)
  run_migrations(eng)

  with eng.connect() as conn:
    assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute(text(
      "SELECT followup_chat_id FROM contribution_autopilot "
      "WHERE record_id = 'dangling'"
    )).scalar_one() is None
    assert conn.execute(text(
      "SELECT followup_chat_id FROM contribution_autopilot "
      "WHERE record_id = 'valid'"
    )).scalar_one() == survivor_id
    assert conn.execute(text(
      "SELECT event_key FROM agent_lifecycle_events ORDER BY event_key"
    )).scalars().all() == ["valid-event"]
    for table in ("gauntlet_tasks", "gauntlet_runs", "delegations"):
      assert conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one() == 0
    assert conn.execute(text(
      "SELECT id FROM chats ORDER BY id"
    )).scalars().all() == [survivor_id]
  assert not (data_dir / "chats" / child_id).exists()
  assert not (data_dir / "chats" / nested_id).exists()
  assert (data_dir / "chats" / survivor_id).exists()
  assert "0031_chat_retention_orphan_repair" in {
    row["version"] for row in schema_migration_history(eng)
  }


def test_gauntlet_history_requires_the_completed_execution_cutover(
  tmp_path, monkeypatch,
):
  """0057 fails closed before generic recovery can revive legacy work."""
  from app.schema_migrations import _detach_retired_gauntlet_history

  eng = create_engine(f"sqlite:///{tmp_path / 'uncut-gauntlet-history.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE apps (id INTEGER PRIMARY KEY)"))
    conn.execute(text(
      "CREATE TABLE gauntlet_runs ("
      "id TEXT PRIMARY KEY, app_id INTEGER REFERENCES apps(id))"
    ))
    conn.execute(text("CREATE TABLE gauntlet_target_mutex (id INTEGER PRIMARY KEY)"))
    conn.execute(text("INSERT INTO apps VALUES (7)"))
    conn.execute(text("INSERT INTO gauntlet_runs VALUES ('run', 7)"))

  monkeypatch.setattr(migrations, "_SCHEMA_MIGRATIONS", (
    ("0057_detach_retired_gauntlet_history", _detach_retired_gauntlet_history),
  ))
  with pytest.raises(RuntimeError, match="prerequisite Gauntlet cutover build"):
    run_migrations(eng)

  with eng.connect() as conn:
    assert conn.execute(text("SELECT * FROM gauntlet_runs")).one() == ("run", 7)
    assert conn.execute(text(
      "SELECT version FROM schema_migrations"
    )).fetchall() == []
    assert conn.exec_driver_sql(
      'PRAGMA foreign_key_list("gauntlet_runs")'
    ).fetchall()


def test_retired_gauntlet_history_detaches_foreign_keys_without_losing_rows(
  tmp_path,
):
  """0057 accepts the atomic cutover marker and retains inert history."""
  from app.schema_migrations import _detach_retired_gauntlet_history

  eng = create_engine(f"sqlite:///{tmp_path / 'gauntlet-history.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE apps (id INTEGER PRIMARY KEY)"))
    conn.execute(text("CREATE TABLE chats (id TEXT PRIMARY KEY)"))
    conn.execute(text("CREATE TABLE delegations (id TEXT PRIMARY KEY)"))
    conn.execute(text(
      "CREATE TABLE gauntlet_runs ("
      "id TEXT PRIMARY KEY, app_id INTEGER REFERENCES apps(id), "
      "parent_chat_id TEXT REFERENCES chats(id), payload JSON)"
    ))
    conn.execute(text(
      "CREATE TABLE gauntlet_tasks ("
      "id TEXT PRIMARY KEY, gauntlet_run_id TEXT REFERENCES gauntlet_runs(id), "
      "delegation_id TEXT REFERENCES delegations(id), cost FLOAT)"
    ))
    conn.execute(text(
      "CREATE TABLE gauntlet_target_mutex ("
      "id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)"
    ))
    conn.execute(text("INSERT INTO apps VALUES (7)"))
    conn.execute(text("INSERT INTO chats VALUES ('controller')"))
    conn.execute(text("INSERT INTO delegations VALUES ('critic')"))
    conn.execute(text(
      "INSERT INTO gauntlet_runs VALUES "
      "('run', 7, 'controller', '{\"goal\":\"preserve\"}')"
    ))
    conn.execute(text(
      "INSERT INTO gauntlet_tasks VALUES ('task', 'run', 'critic', 1.25)"
    ))
    conn.execute(text("INSERT INTO gauntlet_target_mutex VALUES (-1, 1)"))

  _detach_retired_gauntlet_history(eng)
  _detach_retired_gauntlet_history(eng)

  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT id, app_id, parent_chat_id, payload FROM gauntlet_runs"
    )).one() == ("run", 7, "controller", '{"goal":"preserve"}')
    assert conn.execute(text(
      "SELECT id, gauntlet_run_id, delegation_id, cost FROM gauntlet_tasks"
    )).one() == ("task", "run", "critic", 1.25)
    assert conn.execute(text(
      "SELECT id, revision FROM gauntlet_target_mutex"
    )).one() == (-1, 1)
    assert conn.exec_driver_sql(
      'PRAGMA foreign_key_list("gauntlet_runs")'
    ).fetchall() == []
    assert conn.exec_driver_sql(
      'PRAGMA foreign_key_list("gauntlet_tasks")'
    ).fetchall() == []


def test_empty_gauntlet_tables_do_not_require_a_cutover_marker(tmp_path):
  from app.schema_migrations import _detach_retired_gauntlet_history

  eng = create_engine(f"sqlite:///{tmp_path / 'empty-gauntlet-history.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE apps (id INTEGER PRIMARY KEY)"))
    conn.execute(text(
      "CREATE TABLE gauntlet_runs ("
      "id TEXT PRIMARY KEY, app_id INTEGER REFERENCES apps(id))"
    ))

  _detach_retired_gauntlet_history(eng)

  assert inspect(eng).get_foreign_keys("gauntlet_runs") == []


def test_fresh_schema_does_not_recreate_retired_gauntlet_runtime(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
  models.Base.metadata.create_all(eng)

  assert {
    "gauntlet_runs", "gauntlet_tasks", "gauntlet_target_mutex",
  }.isdisjoint(inspect(eng).get_table_names())


def test_project_chat_collection_migration_preserves_and_backfills_legacy_pair(
  tmp_path,
):
  eng = create_engine(f"sqlite:///{tmp_path / 'project-chats.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE apps (id INTEGER PRIMARY KEY)"))
    conn.execute(text(
      "CREATE TABLE chats ("
      "id VARCHAR(64) PRIMARY KEY, title VARCHAR(256) NOT NULL"
      ")"
    ))
    conn.execute(text(
      "CREATE TABLE projects ("
      "id VARCHAR(64) PRIMARY KEY, name VARCHAR(256) NOT NULL, "
      "project_type VARCHAR(128) NOT NULL, root_path VARCHAR(1024) NOT NULL UNIQUE, "
      "chat_id VARCHAR(64) NOT NULL UNIQUE REFERENCES chats(id), "
      "source_app_id INTEGER NULL REFERENCES apps(id) ON DELETE SET NULL, "
      "template_snapshot_json JSON NOT NULL, legacy_source_json JSON NULL, "
      "deleted_at DATETIME NULL, created_at DATETIME NULL, updated_at DATETIME NULL"
      ")"
    ))
    conn.execute(text("INSERT INTO chats (id, title) VALUES ('chat-1', 'Legacy')"))
    conn.execute(text(
      "INSERT INTO projects "
      "(id, name, project_type, root_path, chat_id, template_snapshot_json) "
      "VALUES ('project-1', 'Legacy', 'blank', 'projects/project-1', "
      "'chat-1', '{}')"
    ))

  migrations._add_project_chat_collection(eng)
  migrations._add_project_chat_collection(eng)

  project_columns = {
    column["name"]: column for column in inspect(eng).get_columns("projects")
  }
  chat_columns = {column["name"] for column in inspect(eng).get_columns("chats")}
  assert project_columns["chat_id"]["nullable"] is True
  assert "project_id" in chat_columns
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT project_id FROM chats WHERE id = 'chat-1'"
    )).scalar() == "project-1"
    assert conn.execute(text(
      "SELECT chat_id FROM projects WHERE id = 'project-1'"
    )).scalar() is None


def test_project_artifacts_migration_adds_nullable_column_idempotently(tmp_path):
  """0019 adds artifacts_json to an already-deployed projects table."""
  eng = create_engine(f"sqlite:///{tmp_path / 'project-artifacts.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE apps (id INTEGER PRIMARY KEY)"))
    conn.execute(text(
      "CREATE TABLE projects ("
      "id VARCHAR(64) PRIMARY KEY, name VARCHAR(256) NOT NULL, "
      "project_type VARCHAR(128) NOT NULL, root_path VARCHAR(1024) NOT NULL, "
      "template_snapshot_json JSON NOT NULL)"
    ))
    conn.execute(text(
      "INSERT INTO projects (id, name, project_type, root_path, "
      "template_snapshot_json) VALUES ('p1', 'Legacy', 'blank', "
      "'projects/p1', '{}')"
    ))

  migrations._add_project_artifacts(eng)
  migrations._add_project_artifacts(eng)

  columns = {c["name"] for c in inspect(eng).get_columns("projects")}
  assert "artifacts_json" in columns
  with eng.connect() as conn:
    value = conn.execute(text(
      "SELECT artifacts_json FROM projects WHERE id = 'p1'"
    )).scalar_one()
  assert value is None


def test_project_artifacts_migration_no_projects_table_is_a_noop(tmp_path):
  """Fresh installs (no projects table yet) run the migration harmlessly."""
  eng = create_engine(f"sqlite:///{tmp_path / 'no-projects.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE apps (id INTEGER PRIMARY KEY)"))
  migrations._add_project_artifacts(eng)
  assert "projects" not in inspect(eng).get_table_names()


def test_legacy_project_cutover_materializes_roots_and_drops_runtime_marker(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'legacy-projects.db'}")
  models.Base.metadata.create_all(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE projects ADD COLUMN legacy_source_json JSON NULL"))
  template = {
    "id": "web-app", "name": "Web app", "files": {},
    "skills": ["web"], "dependencies": [],
    "previews": [{
      "id": "site", "name": "Website", "kind": "html", "path": "index.html",
    }],
    "artifact_types": [{
      "id": "website", "name": "Website", "extensions": ["html"],
      "preview": "html", "script": "project-builder.sh", "output": "{source}",
    }],
  }
  with Session(eng) as db:
    app = models.App(
      name="Web Studio", description="Sites", jsx_source="", slug="webstudio",
      source_dir=str(data_dir / "apps" / "webstudio-source"),
      project_templates_json=[template],
    )
    chat = create_chat(id="legacy-project-chat", title="Portfolio", messages=[])
    db.add_all([app, chat])
    db.commit()
    db.refresh(app)
    app_id = app.id

  default_root = data_dir / "apps" / str(app_id) / "files"
  default_root.mkdir(parents=True)
  (default_root / "keep.txt").write_text("owner data", encoding="utf-8")
  portfolio = data_dir / "apps" / str(app_id) / "projects" / "portfolio"
  (portfolio / "files").mkdir(parents=True)
  (portfolio / "files" / "index.html").write_text("<h1>Mine</h1>", encoding="utf-8")
  (portfolio / "chat_id.json").write_text(
    json.dumps({"id": "legacy-project-chat"}), encoding="utf-8",
  )
  (data_dir / "apps" / str(app_id) / "projects.json").write_text(json.dumps([
    {"id": "portfolio", "name": "Portfolio"},
  ]), encoding="utf-8")
  with eng.begin() as conn:
    conn.execute(text(
      "INSERT INTO projects "
      "(id, name, project_type, root_path, chat_id, source_app_id, "
      "template_snapshot_json, legacy_source_json) "
      "VALUES ('already-imported', 'Default', 'webstudio:web-app', :root, NULL, "
      ":app_id, '{}', :legacy)"
    ), {
      "root": f"apps/{app_id}/files", "app_id": app_id,
      "legacy": json.dumps({"app_id": app_id, "project_id": "default"}),
    })

  migrations._materialize_legacy_projects(eng)
  migrations._materialize_legacy_projects(eng)

  assert "legacy_source_json" not in {
    column["name"] for column in inspect(eng).get_columns("projects")
  }
  expected_id = str(uuid.uuid5(
    uuid.NAMESPACE_URL, f"mobius:legacy-project:{app_id}:portfolio",
  ))
  with eng.connect() as conn:
    rows = conn.execute(text(
      "SELECT id, name, root_path, source_app_id, template_snapshot_json, "
      "artifacts_json FROM projects ORDER BY id"
    )).mappings().all()
    assert len(rows) == 2
    imported = next(row for row in rows if row["id"] == expected_id)
    assert imported["name"] == "Portfolio"
    assert imported["root_path"] == f"apps/{app_id}/projects/portfolio/files"
    assert imported["source_app_id"] == app_id
    snapshot = imported["template_snapshot_json"]
    artifacts = imported["artifacts_json"]
    if isinstance(snapshot, str):
      snapshot = json.loads(snapshot)
    if isinstance(artifacts, str):
      artifacts = json.loads(artifacts)
    assert snapshot["key"] == "webstudio:web-app"
    assert [(row["id"], row["builder"], row["source"]) for row in artifacts] == [
      ("site", "website", "index.html"),
    ]
    assert conn.execute(text(
      "SELECT project_id FROM chats WHERE id = 'legacy-project-chat'"
    )).scalar_one() == expected_id
  assert (default_root / "keep.txt").read_text(encoding="utf-8") == "owner data"
  assert (portfolio / "files" / "index.html").read_text(encoding="utf-8") == "<h1>Mine</h1>"


def test_legacy_project_cutover_is_empty_on_fresh_state(tmp_path, monkeypatch):
  data_dir = tmp_path / "data"
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'fresh-projects.db'}")
  models.Base.metadata.create_all(eng)

  migrations._materialize_legacy_projects(eng)
  migrations._materialize_legacy_projects(eng)

  assert "legacy_source_json" not in {
    column["name"] for column in inspect(eng).get_columns("projects")
  }
  with eng.connect() as conn:
    assert conn.execute(text("SELECT COUNT(*) FROM projects")).scalar_one() == 0


def test_shared_app_path_state_migrates_prototype_data_without_runtime_columns(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  instance_id = "11111111-1111-4111-8111-111111111111"
  snapshot_path = f"shared/app-instances/{instance_id}/build"
  (data_dir / snapshot_path).mkdir(parents=True)
  eng = create_engine(f"sqlite:///{tmp_path / 'shared-state.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE shared_app_instances ("
      "id VARCHAR(64) PRIMARY KEY, snapshot_path VARCHAR(2048) NOT NULL, "
      "state_json JSON NOT NULL, revision INTEGER NOT NULL)"
    ))
    conn.execute(text(
      "INSERT INTO shared_app_instances (id, snapshot_path, state_json, revision) "
      "VALUES (:id, :snapshot_path, :state_json, 7)"
    ), {
      "id": instance_id,
      "snapshot_path": snapshot_path,
      "state_json": json.dumps({"board.json": {"cards": ["kept"]}}),
    })

  migrations._migrate_shared_app_state_files(eng)

  assert json.loads((
    data_dir / "shared" / "app-instances" / instance_id / "data" / "board.json"
  ).read_text(encoding="utf-8")) == {"cards": ["kept"]}
  with eng.connect() as conn:
    migrated = conn.execute(text(
      "SELECT state_json, revision FROM shared_app_instances WHERE id = :id"
    ), {"id": instance_id}).mappings().one()
  assert json.loads(migrated["state_json"]) == {}
  assert migrated["revision"] == 0
  change_columns = {
    column["name"] for column in inspect(eng).get_columns("shared_app_changes")
  }
  assert change_columns == {
    "id", "instance_id", "kind", "path", "version", "actor_key",
    "display_name", "created_at",
  }
  change_indexes = {
    index["name"] for index in inspect(eng).get_indexes("shared_app_changes")
  }
  assert change_indexes == {
    "ix_shared_app_changes_created_at",
    "ix_shared_app_changes_instance_id",
  }
  assert "state_json" not in models.SharedAppInstance.__table__.columns
  assert "revision" not in models.SharedAppInstance.__table__.columns


def test_project_artifact_drawer_migration_is_self_contained_and_idempotent(
  tmp_path,
):
  eng = create_engine(f"sqlite:///{tmp_path / 'artifact-drawer.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE projects (id VARCHAR(64) PRIMARY KEY)"))

  migrations._add_project_artifact_drawer_state(eng)
  migrations._add_project_artifact_drawer_state(eng)

  columns = {
    column["name"]: column
    for column in inspect(eng).get_columns("project_artifact_drawer_state")
  }
  assert set(columns) == {"project_id", "artifact_id", "last_opened_at"}
  assert columns["last_opened_at"]["nullable"] is False
  assert inspect(eng).get_pk_constraint(
    "project_artifact_drawer_state"
  )["constrained_columns"] == ["project_id", "artifact_id"]


def test_pending_question_migration_backfills_only_active_latest_question(
  tmp_path,
):
  eng = create_engine(f"sqlite:///{tmp_path / 'pending-question.db'}")
  question = {
    "type": "question",
    "question_id": "q-active",
    "questions": [{"id": "choice", "question": "Choose"}],
  }
  transcript = [
    {"role": "user", "content": "start"},
    {
      "role": "assistant",
      # Output after the card is why the marker must be position-independent.
      "blocks": [question, {"type": "text", "content": "parallel output"}],
    },
  ]
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE chats ("
      "id VARCHAR(64) PRIMARY KEY, messages JSON, deleted_at DATETIME NULL)"
    ))
    conn.execute(text(
      "CREATE TABLE chat_runs ("
      "id VARCHAR(64) PRIMARY KEY, chat_id VARCHAR(64), status VARCHAR(32))"
    ))
    for chat_id in ("active", "completed", "superseded"):
      messages = transcript
      if chat_id == "superseded":
        messages = [*transcript, {"role": "user", "content": "move on"}]
      conn.execute(text(
        "INSERT INTO chats (id, messages) VALUES (:id, :messages)"
      ), {"id": chat_id, "messages": json.dumps(messages)})
    conn.execute(text(
      "INSERT INTO chat_runs (id, chat_id, status) VALUES "
      "('r-active', 'active', 'running'), "
      "('r-completed', 'completed', 'completed'), "
      "('r-superseded', 'superseded', 'running')"
    ))

  migrations._add_chat_pending_question_id(eng)
  migrations._add_chat_pending_question_id(eng)

  assert "pending_question_id" in {
    column["name"] for column in inspect(eng).get_columns("chats")
  }
  with eng.connect() as conn:
    markers = dict(conn.execute(text(
      "SELECT id, pending_question_id FROM chats ORDER BY id"
    )).all())
  assert markers == {
    "active": "q-active",
    "completed": None,
    "superseded": None,
  }


def test_active_assistant_identity_migration_backfills_live_and_parked_rows(
  tmp_path,
):
  eng = create_engine(f"sqlite:///{tmp_path / 'assistant-identity.db'}")
  parked_messages = [
    {
      "id": "assistant-older",
      "role": "assistant",
      "blocks": [{
        "type": "question",
        "question_id": "q-older",
        "answers": {"pick": "done"},
      }],
    },
    {"role": "user", "hidden": True, "kind": "wait_result"},
    {
      "id": "assistant-current",
      "role": "assistant",
      "blocks": [{
        "type": "question",
        "question_id": "q-current",
      }],
    },
  ]
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE chats ("
      "id VARCHAR(64) PRIMARY KEY, messages JSON, live_assistant JSON, "
      "pending_question_id VARCHAR(64), deleted_at DATETIME NULL)"
    ))
    rows = (
      (
        "live",
        [],
        {"id": "assistant-live", "role": "assistant", "blocks": []},
        None,
        None,
      ),
      ("parked", parked_messages, None, "q-current", None),
      (
        "parked-with-stale-live",
        parked_messages,
        {"id": "assistant-stale", "role": "assistant", "blocks": []},
        "q-current",
        None,
      ),
      ("missing-question", parked_messages, None, "q-missing", None),
      ("historical-only", parked_messages, None, None, None),
      ("idless", [{
        "role": "assistant",
        "blocks": [{"type": "question", "question_id": "q-idless"}],
      }], None, "q-idless", None),
      (
        "deleted",
        [],
        {"id": "assistant-deleted", "role": "assistant", "blocks": []},
        None,
        "2026-08-25 12:00:00",
      ),
    )
    for chat_id, messages, live, pending_question_id, deleted_at in rows:
      conn.execute(text(
        "INSERT INTO chats "
        "(id, messages, live_assistant, pending_question_id, deleted_at) "
        "VALUES (:id, :messages, :live, :pending, :deleted_at)"
      ), {
        "id": chat_id,
        "messages": json.dumps(messages),
        "live": json.dumps(live) if live is not None else None,
        "pending": pending_question_id,
        "deleted_at": deleted_at,
      })

  migrations._add_chat_active_assistant_identity(eng)
  # Simulate a process death after SQLite committed the ALTER/backfill but
  # before the ledger marker: a retry sees the column and must still repair any
  # row whose scalar did not land.
  with eng.begin() as conn:
    conn.execute(text(
      "UPDATE chats SET active_assistant_message_id = NULL "
      "WHERE id IN ('parked', 'idless')"
    ))
  migrations._add_chat_active_assistant_identity(eng)

  assert "active_assistant_message_id" in {
    column["name"] for column in inspect(eng).get_columns("chats")
  }
  with eng.connect() as conn:
    migrated = conn.execute(text(
      "SELECT id, active_assistant_message_id, messages "
      "FROM chats ORDER BY id"
    )).mappings().all()
  owners = {
    row["id"]: row["active_assistant_message_id"] for row in migrated
  }
  assert owners == {
    "deleted": None,
    "historical-only": None,
    "idless": None,
    "live": "assistant-live",
    "missing-question": None,
    "parked": "assistant-current",
    "parked-with-stale-live": "assistant-current",
  }
  idless = next(row for row in migrated if row["id"] == "idless")
  idless_messages = (
    json.loads(idless["messages"])
    if isinstance(idless["messages"], str)
    else idless["messages"]
  )
  assert "id" not in idless_messages[-1]


def test_connections_manage_reaches_a_ledgered_database(tmp_path):
  """The 2026-08-04 outage: a column added only to recorded 0001 never
  arrives on a database whose ledger already contains 0001. A numbered,
  schema-gated migration must add it — including on a hand-patched table."""
  eng = create_engine(f"sqlite:///{tmp_path / 'ledgered-apps.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps ("
      "id INTEGER PRIMARY KEY, name VARCHAR(255), slug VARCHAR(128), "
      "token_nonce VARCHAR(32), capability_contract JSON)"
    ))
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    # The ledger says every pre-0009 migration ran cleanly — exactly the
    # production state where the ORM expected a column the DB lacked.
    for version in (
      "0001_legacy_schema_convergence",
      "0002_chat_run_goal_objective",
      "0003_chat_run_root_identity",
      "0004_app_identity_required",
      "0005_connectors",
      "0006_connector_capability_identity",
      "0007_chat_has_messages",
      "0008_chat_search_documents",
    ):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) "
        "VALUES (:version, '2026-08-04 00:00:00')"
      ), {"version": version})

  run_migrations(eng)
  columns = {c["name"] for c in inspect(eng).get_columns("apps")}
  assert "connections_manage" in columns
  # Idempotent over the hand-patched production shape too.
  run_migrations(eng)
  assert "0009_app_connections_manage" in {
    entry["version"] for entry in schema_migration_history(eng)
  }


def test_connect_manage_reaches_a_fully_ledgered_database(tmp_path):
  """The append-only migration grants existing installs the new column."""
  eng = create_engine(f"sqlite:///{tmp_path / 'connect-manage.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps ("
      "id INTEGER PRIMARY KEY, name VARCHAR(255), slug VARCHAR(128), "
      "token_nonce VARCHAR(32), capability_contract JSON)"
    ))
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0016_app_connect_manage"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) "
        "VALUES (:version, '2026-08-23 00:00:00')"
      ), {"version": version})

  run_migrations(eng)
  columns = {column["name"] for column in inspect(eng).get_columns("apps")}
  assert "connect_manage" in columns
  run_migrations(eng)
  assert "0016_app_connect_manage" in {
    entry["version"] for entry in schema_migration_history(eng)
  }


def test_legacy_chat_models_pin_only_established_unselected_chats(
  tmp_path, monkeypatch,
):
  """0018 repairs invisible defaults without creating a new default path."""
  data_dir = tmp_path / "data"
  shared = data_dir / "shared"
  shared.mkdir(parents=True)
  (shared / "agent-settings.json").write_text(json.dumps({
    "model": "gpt-5.6-sol",
    "effort": "xhigh",
  }))
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'legacy-chat-models.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  established = [
    {"role": "user", "content": "hello"},
    {"role": "assistant", "content": "hi"},
  ]
  with Session(eng) as session:
    session.add(models.Owner(
      username="owner",
      hashed_password="hash",
      provider="codex",
    ))
    session.add(models.App(
      id=99, name="Test app", slug="test-app", source_dir="test-app",
    ))
    rows = [
      create_chat(
        id="claude-source-old", title="Old Claude choice", provider="claude",
        messages=[], agent_settings_json={"model": "claude-sonnet-4-6"},
        activity_at=datetime(2026, 8, 20),
      ),
      create_chat(
        id="claude-source-current", title="Current Claude choice",
        provider="claude", messages=[],
        agent_settings_json={"model": "claude-opus-4-8"},
        activity_at=datetime(2026, 8, 22),
      ),
      # A newer app-owned model is not evidence of the owner's picker choice.
      create_chat(
        id="claude-app-source", title="App model", provider="claude",
        messages=[], agent_settings_json={"model": "claude-fable-5"},
        created_by_app_id=99, activity_at=datetime(2026, 8, 23),
      ),
      create_chat(
        id="legacy-claude", title="Legacy Claude", provider="claude",
        messages=established, agent_settings_json=None,
      ),
      create_chat(
        id="legacy-codex", title="Legacy Codex", provider="codex",
        messages=established,
        agent_settings_json={"effort": "high", "project_id": "alpha"},
      ),
      create_chat(
        id="legacy-app", title="Legacy app", provider="claude",
        messages=established, created_by_app_id=99,
        agent_settings_json={"report_kind": "reflection"},
      ),
      create_chat(
        id="empty-chat", title="First run", provider="codex",
        messages=[{"role": "user", "content": "not completed"}],
        agent_settings_json={"effort": "medium"},
      ),
      create_chat(
        id="deleted-chat", title="Deleted", provider="codex",
        messages=established, agent_settings_json=None,
        deleted_at=datetime(2026, 8, 22),
      ),
      create_chat(
        id="explicit-chat", title="Explicit", provider="codex",
        messages=established,
        agent_settings_json={"model": "gpt-5.5", "effort": "low"},
      ),
    ]
    session.add_all(rows)
    session.commit()

  _fill_previous_release_transcripts(eng)
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before(
      "0018_explicit_legacy_chat_models",
    ):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) "
        "VALUES (:version, '2026-08-23 00:00:00')"
      ), {"version": version})

  run_migrations(eng)
  with Session(eng) as session:
    settings = {
      row.id: row.agent_settings_json
      for row in session.query(models.Chat).all()
    }
  assert settings["legacy-claude"] == {"model": "claude-opus-4-8"}
  assert settings["legacy-codex"] == {
    "effort": "high",
    "project_id": "alpha",
    "model": "gpt-5.6-sol",
  }
  assert settings["legacy-app"] == {
    "report_kind": "reflection",
    "model": "claude-opus-4-8",
  }
  assert settings["empty-chat"] == {
    "effort": "medium", "model": "gpt-5.6-sol",
  }
  assert settings["deleted-chat"] is None
  assert settings["explicit-chat"] == {"model": "gpt-5.5", "effort": "low"}

  # Simulate a crash after the data commit but before the ledger insert. The
  # retry must no-op rather than revising any newly explicit conversation.
  with eng.begin() as conn:
    conn.execute(text(
      "DELETE FROM schema_migrations "
      "WHERE version = '0018_explicit_legacy_chat_models'"
    ))
  run_migrations(eng)
  with Session(eng) as session:
    assert session.get(models.Chat, "legacy-codex").agent_settings_json == {
      "effort": "high",
      "project_id": "alpha",
      "model": "gpt-5.6-sol",
    }


def test_legacy_chat_models_never_invent_a_provider_default(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  shared = data_dir / "shared"
  shared.mkdir(parents=True)
  (shared / "agent-settings.json").write_text(json.dumps({
    "model": "gpt-5.6-sol",
  }))
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'no-invented-model.db'}")
  models.Base.metadata.create_all(eng)
  transcript = [
    {"role": "user", "content": "hello"},
    {"role": "assistant", "content": "hi"},
  ]
  with Session(eng) as session:
    session.add(models.Owner(
      username="owner",
      hashed_password="hash",
      provider="codex",
    ))
    session.add_all([
      create_chat(
        id="known-provider-choice", title="Codex", provider="codex",
        messages=transcript, agent_settings_json=None,
      ),
      create_chat(
        id="no-provider-choice", title="Claude", provider="claude",
        messages=transcript, agent_settings_json=None,
      ),
    ])
    session.commit()

  _fill_previous_release_transcripts(eng)
  migrations._pin_established_legacy_chat_models(eng)
  migrations._pin_established_legacy_chat_models(eng)

  with Session(eng) as session:
    assert session.get(
      models.Chat, "known-provider-choice",
    ).agent_settings_json == {"model": "gpt-5.6-sol"}
    assert session.get(
      models.Chat, "no-provider-choice",
    ).agent_settings_json is None


def test_legacy_chat_models_preserve_malformed_settings(tmp_path, monkeypatch):
  data_dir = tmp_path / "data"
  shared = data_dir / "shared"
  shared.mkdir(parents=True)
  (shared / "agent-settings.json").write_text(json.dumps({
    "model": "gpt-5.6-sol",
  }))
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'malformed-settings.db'}")
  models.Base.metadata.create_all(eng)
  with Session(eng) as session:
    session.add(models.Owner(
      username="owner",
      hashed_password="hash",
      provider="codex",
    ))
    session.add(create_chat(
      id="malformed-settings",
      title="Malformed settings",
      provider="codex",
      messages=[
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
      ],
      agent_settings_json=None,
    ))
    session.commit()
  with eng.begin() as conn:
    conn.execute(text(
      "UPDATE chats SET agent_settings_json = '{malformed' "
      "WHERE id = 'malformed-settings'"
    ))

  migrations._pin_established_legacy_chat_models(eng)

  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT agent_settings_json FROM chats WHERE id = 'malformed-settings'"
    )).scalar_one() == "{malformed"


def test_hosted_publication_reaches_a_fully_ledgered_private_app(tmp_path):
  """0013 adds snapshot fields and a closed public contract to old rows."""
  eng = create_engine(f"sqlite:///{tmp_path / 'ledgered-public-apps.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps ("
      "id INTEGER PRIMARY KEY, name VARCHAR(255), slug VARCHAR(128), "
      "token_nonce VARCHAR(32), capability_contract JSON)"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES "
      "(1, 'Old app', 'old-app', 'nonce', :contract)"
    ), {"contract": json.dumps({"schema": 4, "runtime": {}})})
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0013_app_hosted_publication"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) "
        "VALUES (:version, '2026-08-15 00:00:00')"
      ), {"version": version})

  run_migrations(eng)
  columns = {c["name"] for c in inspect(eng).get_columns("apps")}
  assert "public_enabled" not in columns
  assert "public_bundle_path" in columns
  with eng.connect() as conn:
    public_bundle, raw_contract = conn.execute(text(
      "SELECT public_bundle_path, capability_contract FROM apps WHERE id = 1"
    )).one()
  contract = json.loads(raw_contract) if isinstance(raw_contract, str) else raw_contract
  assert public_bundle is None
  assert contract["schema"] == 6
  assert contract["public"] == {"network": []}
  assert "0013_app_hosted_publication" in {
    entry["version"] for entry in schema_migration_history(eng)
  }


def test_hosted_publication_migrates_the_unmerged_live_flag_to_a_snapshot(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  compiled = tmp_path / "compiled"
  compiled.mkdir()
  module = b"export default function App(){return null}\n"
  digest = hashlib.sha256(module).hexdigest()
  installed_bundle = compiled / f"app-1-{digest}.js"
  installed_bundle.write_bytes(module)
  eng = create_engine(f"sqlite:///{tmp_path / 'flag-to-snapshot.db'}")
  contract = {"schema": 5, "public": {"network": []}}
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps ("
      "id INTEGER PRIMARY KEY, name VARCHAR(255), slug VARCHAR(128), "
      "token_nonce VARCHAR(32), compiled_path VARCHAR(512), "
      "source_commit VARCHAR(64), capability_contract JSON, "
      "share_manifest_url VARCHAR(1024), "
      "public_enabled BOOLEAN NOT NULL DEFAULT FALSE)"
    ))
    conn.execute(text(
      "INSERT INTO apps VALUES "
      "(1, 'Live app', 'live-app', 'nonce', :bundle, :commit, :contract, "
      ":manifest, TRUE)"
    ), {
      "bundle": str(installed_bundle),
      "commit": "a" * 40,
      "contract": json.dumps(contract),
      "manifest": "https://example.test/live-app/mobius.json",
    })
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0013_app_hosted_publication"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) "
        "VALUES (:version, '2026-08-15 00:00:00')"
      ), {"version": version})

  run_migrations(eng)

  columns = {c["name"] for c in inspect(eng).get_columns("apps")}
  assert "public_enabled" not in columns
  assert "share_manifest_url" not in columns
  with eng.connect() as conn:
    row = conn.execute(text(
      "SELECT published_manifest_url, public_bundle_path, "
      "public_name, public_bundle_digest, public_source_commit, "
      "public_access_contract, "
      "public_token_nonce "
      "FROM apps WHERE id = 1"
    )).one()
  assert row.published_manifest_url == "https://example.test/live-app/mobius.json"
  assert row.public_name == "Live app"
  assert Path(row.public_bundle_path).read_bytes() == module
  assert Path(row.public_bundle_path) != installed_bundle
  assert row.public_bundle_digest == digest
  assert row.public_source_commit == "a" * 40
  public_access = (
    json.loads(row.public_access_contract)
    if isinstance(row.public_access_contract, str)
    else row.public_access_contract
  )
  assert public_access == {
    "network": [],
    "storage": {"read": False, "write_prefix": None},
  }
  assert len(row.public_token_nonce) == 32


def test_connector_oauth_gcloud_migration_upgrades_legacy_rows_idempotently(
  tmp_path,
):
  """An existing OAuth grant gains Google fields without losing its mode.

  Deleting the ledger marker after the first run simulates a crash after the
  ALTER statements committed but before the migration was recorded. The retry
  must see the columns, preserve the legacy row, and complete normally.
  """
  eng = create_engine(f"sqlite:///{tmp_path / 'legacy-connector-oauth.db'}")
  previous_versions = (
    "0001_legacy_schema_convergence",
    "0002_chat_run_goal_objective",
    "0003_chat_run_root_identity",
    "0004_app_identity_required",
    "0005_connectors",
    "0006_connector_capability_identity",
    "0007_chat_has_messages",
    "0008_chat_search_documents",
    "0009_app_connections_manage",
    "0010_chat_pending_question_id",
    "0011_delegation_parent_wake",
  )
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
    conn.execute(text(
      "CREATE TABLE connector_oauth ("
      "connector_id INTEGER PRIMARY KEY, resource VARCHAR(2048) NOT NULL, "
      "issuer VARCHAR(512) NOT NULL, "
      "authorization_endpoint VARCHAR(2048) NOT NULL, "
      "token_endpoint VARCHAR(2048) NOT NULL, "
      "registration_endpoint VARCHAR(2048), "
      "revocation_endpoint VARCHAR(2048), "
      "scopes_advertised JSON NOT NULL, access_token_encrypted TEXT, "
      "refresh_token_encrypted TEXT, access_expires_at DATETIME, "
      "scopes_granted JSON NOT NULL, connected_at DATETIME)"
    ))
    conn.execute(text(
      "INSERT INTO connector_oauth "
      "(connector_id, resource, issuer, authorization_endpoint, "
      "token_endpoint, scopes_advertised, access_token_encrypted, "
      "refresh_token_encrypted, scopes_granted) VALUES "
      "(7, 'https://mcp.example/mcp', 'https://issuer.example', "
      "'https://issuer.example/auth', 'https://issuer.example/token', "
      "'[]', 'sealed-access', 'sealed-refresh', '[]')"
    ))
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in previous_versions:
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) "
        "VALUES (:version, '2026-08-06 00:00:00')"
      ), {"version": version})

  run_migrations(eng)
  with eng.begin() as conn:
    conn.execute(text(
      "DELETE FROM schema_migrations "
      "WHERE version = '0012_connector_oauth_gcloud'"
    ))
  run_migrations(eng)

  columns = {
    column["name"]: column
    for column in inspect(eng).get_columns("connector_oauth")
  }
  assert set((
    "auth_mode", "client_id", "client_secret_encrypted", "user_project",
  )).issubset(columns)
  assert columns["auth_mode"]["nullable"] is False
  assert columns["auth_mode"]["default"] is not None
  with eng.connect() as conn:
    row = conn.execute(text(
      "SELECT auth_mode, client_id, client_secret_encrypted, user_project, "
      "access_token_encrypted, refresh_token_encrypted "
      "FROM connector_oauth WHERE connector_id = 7"
    )).one()
  assert tuple(row) == (
    "browser", None, None, None, "sealed-access", "sealed-refresh",
  )
  assert "0012_connector_oauth_gcloud" in {
    entry["version"] for entry in schema_migration_history(eng)
  }


def test_mapped_schema_gaps_reports_missing_columns(tmp_path):
  from app.database import Base
  from app.schema_migrations import mapped_schema_gaps

  eng = create_engine(f"sqlite:///{tmp_path / 'parity.db'}")
  Base.metadata.create_all(bind=eng)
  assert mapped_schema_gaps(eng) == []
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE apps DROP COLUMN connections_manage"))
  assert "apps.connections_manage" in mapped_schema_gaps(eng)


def test_connectors_migration_preserves_preview_era_rows(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'preview-connectors.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps ("
      "id INTEGER PRIMARY KEY, name VARCHAR(255), slug VARCHAR(128), "
      "source_dir VARCHAR(512))"
    ))
    conn.execute(text(
      "CREATE TABLE connectors ("
      "id INTEGER PRIMARY KEY, slug VARCHAR(64) NOT NULL UNIQUE, "
      "name VARCHAR(128) NOT NULL, url VARCHAR(2048) NOT NULL, "
      "auth_header VARCHAR(64), auth_value_encrypted TEXT, "
      "enabled BOOLEAN NOT NULL DEFAULT TRUE, tools_json JSON NOT NULL, "
      "est_tokens INTEGER NOT NULL DEFAULT 0, status VARCHAR(16) NOT NULL, "
      "status_detail TEXT, created_at DATETIME, last_checked_at DATETIME)"
    ))
    # Simulate a preview checkout that already recorded the original table
    # migration before immutable broker identities were added in 0006.
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    conn.execute(text(
      "INSERT INTO schema_migrations (version, applied_at) "
      "VALUES ('0005_connectors', '2026-08-03 00:00:00')"
    ))
    conn.execute(text(
      "INSERT INTO connectors ("
      "id, slug, name, url, auth_header, auth_value_encrypted, enabled, "
      "tools_json, est_tokens, status) VALUES ("
      "7, 'preview', 'Preview', 'https://mcp.example/mcp', "
      "'Authorization', 'encrypted-preview-key', TRUE, '[]', 0, 'ok')"
    ))

  run_migrations(eng)
  run_migrations(eng)

  with eng.connect() as conn:
    row = conn.execute(text(
      "SELECT slug, url, auth_value_encrypted, capability_id "
      "FROM connectors WHERE id = 7"
    )).one()
  assert tuple(row[:3]) == (
    "preview", "https://mcp.example/mcp", "encrypted-preview-key",
  )
  assert isinstance(row.capability_id, str) and len(row.capability_id) == 64
  assert "0005_connectors" in {
    entry["version"] for entry in schema_migration_history(eng)
  }
  assert "0006_connector_capability_identity" in {
    entry["version"] for entry in schema_migration_history(eng)
  }


def test_chat_message_summary_migration_backfills_legacy_transcripts(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'chat-message-summary.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
    conn.execute(text(
      "CREATE TABLE chats ("
      "id VARCHAR(64) PRIMARY KEY, title VARCHAR(255), messages JSON, "
      "updated_at DATETIME)"
    ))
    conn.execute(text(
      "INSERT INTO chats (id, title, messages) VALUES "
      "('empty', 'Empty', '[]'), "
      "('spaced-empty', 'Spaced empty', '[ ]'), "
      "('started', 'Started', '[{\"role\": \"user\"}]')"
    ))

  run_migrations(eng)
  run_migrations(eng)

  columns = {item["name"] for item in inspect(eng).get_columns("chats")}
  with eng.connect() as conn:
    values = conn.execute(text(
      "SELECT id, has_messages FROM chats ORDER BY id"
    )).all()
  assert "has_messages" in columns
  assert values == [("empty", 0), ("spaced-empty", 0), ("started", 1)]
  assert "0007_chat_has_messages" in {
    row["version"] for row in schema_migration_history(eng)
  }


def test_chat_search_migration_replaces_runtime_schema_and_uses_one_docs_index(
  tmp_path,
):
  eng = create_engine(f"sqlite:///{tmp_path / 'chat-search-schema.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
    conn.execute(text(
      "CREATE TABLE chat_search_docs ("
      "id INTEGER PRIMARY KEY, chat_id TEXT, msg_idx INTEGER, text TEXT)"
    ))
    conn.execute(text(
      "CREATE INDEX chat_search_docs_chat ON chat_search_docs (chat_id)"
    ))
    conn.execute(text(
      "CREATE VIRTUAL TABLE chat_search_fts USING fts5("
      "text, content='chat_search_docs', content_rowid='id')"
    ))
    conn.execute(text(
      "CREATE TRIGGER chat_search_docs_ai "
      "AFTER INSERT ON chat_search_docs BEGIN "
      "INSERT INTO chat_search_fts(rowid, text) VALUES (new.id, new.text); "
      "END"
    ))
    conn.execute(text(
      "CREATE TRIGGER chat_search_docs_ad "
      "AFTER DELETE ON chat_search_docs BEGIN "
      "INSERT INTO chat_search_fts(chat_search_fts, rowid, text) "
      "VALUES ('delete', old.id, old.text); END"
    ))
    conn.execute(text(
      "CREATE TABLE chat_search_state ("
      "chat_id TEXT PRIMARY KEY, indexed_updated_at TEXT)"
    ))
    conn.execute(text(
      "CREATE TABLE chat_search_meta (key TEXT PRIMARY KEY, value TEXT)"
    ))
    conn.execute(text(
      "INSERT INTO chat_search_docs (chat_id, msg_idx, text) "
      "VALUES ('runtime-chat', 0, 'discarded derived prose')"
    ))

  run_migrations(eng)
  run_migrations(eng)

  inspector = inspect(eng)
  tables = set(inspector.get_table_names())
  columns = {
    column["name"] for column in inspector.get_columns("chat_search_docs")
  }
  indexes = inspector.get_indexes("chat_search_docs")
  with eng.connect() as conn:
    doc_count = conn.execute(text(
      "SELECT COUNT(*) FROM chat_search_docs"
    )).scalar_one()
    triggers = {
      row[0] for row in conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' "
        "AND name LIKE 'chat_search_docs_%'"
      ))
    }
    plan = " ".join(
      row[-1] for row in conn.execute(text(
        "EXPLAIN QUERY PLAN SELECT id, msg_idx, ts, role, text "
        "FROM chat_search_docs WHERE chat_id = 'runtime-chat' "
        "ORDER BY msg_idx"
      ))
    )

  assert {"chat_search_docs", "chat_search_state", "chat_search_fts"} <= tables
  assert "chat_search_meta" not in tables
  assert columns == {"id", "chat_id", "msg_idx", "ts", "role", "text"}
  assert doc_count == 0
  assert triggers == {"chat_search_docs_ai", "chat_search_docs_ad"}
  assert [
    (index["name"], index["column_names"], index["unique"])
    for index in indexes
  ] == [(
    "ix_chat_search_docs_chat_message",
    ["chat_id", "msg_idx"],
    1,
  )]
  assert "USING INDEX ix_chat_search_docs_chat_message" in plan
  assert "0008_chat_search_documents" in {
    row["version"] for row in schema_migration_history(eng)
  }


def test_chat_search_migration_emits_plain_postgres_documents_without_fts():
  statements = []

  class RecordingConnection:
    dialect = SimpleNamespace(name="postgresql")

    def begin(self):
      return self

    def __enter__(self):
      return self

    def __exit__(self, *_args):
      return False

    def execute(self, statement):
      statements.append(str(statement))

  migrations._create_chat_search_tables(RecordingConnection())

  emitted = "\n".join(statements)
  assert "DROP TABLE IF EXISTS chat_search_docs" in emitted
  assert "DROP TABLE IF EXISTS chat_search_meta" in emitted
  assert "id BIGSERIAL PRIMARY KEY" in emitted
  assert "CREATE TABLE chat_search_state" in emitted
  assert "ts BIGINT" in emitted
  assert emitted.count("CREATE UNIQUE INDEX") == 1
  assert "ON chat_search_docs (chat_id, msg_idx)" in emitted
  assert "VIRTUAL TABLE" not in emitted
  assert "CREATE TRIGGER" not in emitted


def test_chat_run_root_migration_backfills_existing_physical_runs(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'run-root.db'}")
  applied_at = datetime(2026, 8, 1)
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps ("
      "id INTEGER PRIMARY KEY, name VARCHAR(128), "
      "slug VARCHAR(128), source_dir VARCHAR(512))"
    ))
    conn.execute(text(
      "CREATE TABLE chat_runs ("
      "id VARCHAR(64) PRIMARY KEY, chat_id VARCHAR(64) NOT NULL, "
      "status VARCHAR(16) NOT NULL)"
    ))
    conn.execute(text(
      "INSERT INTO chat_runs (id, chat_id, status) "
      "VALUES ('physical-old', 'chat-old', 'completed')"
    ))
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    conn.execute(text(
      "INSERT INTO schema_migrations (version, applied_at) VALUES "
      "('0001_legacy_schema_convergence', :at), "
      "('0002_chat_run_goal_objective', :at)"
    ), {"at": applied_at})

  run_migrations(eng)

  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT root_run_id FROM chat_runs WHERE id = 'physical-old'"
    )).scalar_one() == "physical-old"


def test_goal_migration_backfills_only_the_running_turns_initiating_goal(
  tmp_path,
):
  eng = create_engine(f"sqlite:///{tmp_path / 'goal-run.db'}")
  models.Base.metadata.create_all(eng)
  started_at = datetime(2026, 7, 31, 12, 0, 0)
  started_ms = int(started_at.replace(tzinfo=UTC).timestamp() * 1000)
  with Session(eng) as session:
    session.add(create_chat(
      id="goal-chat",
      title="Goal",
      messages=[
        {
          "role": "user",
          "content": "/goal finish the migration",
          "ts": started_ms - 5,
        },
        {"role": "assistant", "content": "Working", "ts": started_ms + 5},
        {
          "role": "user",
          "content": "A steered question",
          "ts": started_ms + 10,
        },
      ],
      pending_messages=[],
    ))
    session.add(models.ChatRun(
      id="goal-run",
      chat_id="goal-chat",
      status="running",
      provider="codex",
      started_at=started_at,
    ))
    session.commit()
  _fill_previous_release_transcripts(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE chat_runs DROP COLUMN goal_objective"))

  run_migrations(eng)
  run_migrations(eng)

  with eng.connect() as conn:
    objective = conn.execute(text(
      "SELECT goal_objective FROM chat_runs WHERE id = 'goal-run'"
    )).scalar_one()
  assert objective == "finish the migration"


def test_goal_plan_migration_adds_snapshot_and_revision_to_existing_runs(
  tmp_path,
):
  eng = create_engine(f"sqlite:///{tmp_path / 'goal-plan.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE chat_runs DROP COLUMN goal_plan_json"))
    conn.execute(text("ALTER TABLE chat_runs DROP COLUMN goal_plan_revision"))
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0014_chat_run_goal_plan"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) "
        "VALUES (:version, :at)"
      ), {"version": version, "at": datetime(2026, 8, 18)})

  run_migrations(eng)
  run_migrations(eng)

  columns = {column["name"]: column for column in inspect(eng).get_columns("chat_runs")}
  assert "goal_plan_json" in columns
  assert "goal_plan_revision" in columns
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT COUNT(*) FROM schema_migrations "
      "WHERE version = '0014_chat_run_goal_plan'"
    )).scalar_one() == 1


def test_goal_identity_migration_preserves_distinct_historical_roots_and_index(
  tmp_path,
):
  eng = create_engine(f"sqlite:///{tmp_path / 'goal-identity.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with Session(eng) as session:
    session.add(create_chat(id="goal-chat", title="Goal", messages=[]))
    session.add_all([
      models.ChatRun(
        id="planned", root_run_id="planned", chat_id="goal-chat",
        status="interrupted", provider="codex", goal_objective="Ship",
        started_at=datetime(2026, 8, 18, 10),
      ),
      models.ChatRun(
        id="recovered", root_run_id="recovered", chat_id="goal-chat",
        status="running", provider="codex", goal_objective="Ship",
        started_at=datetime(2026, 8, 18, 11),
      ),
    ])
    session.commit()
  with eng.begin() as conn:
    conn.execute(text("UPDATE chat_runs SET goal_plan_json = :plan WHERE id = 'planned'"),
                 {"plan": json.dumps({"version": 1, "tasks": []})})
    conn.execute(text("DROP INDEX ix_chat_runs_goal_id"))
    conn.execute(text("ALTER TABLE chat_runs DROP COLUMN goal_id"))
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0015_chat_run_goal_identity"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 8, 18)})

  run_migrations(eng)
  with eng.connect() as conn:
    rows = conn.execute(text(
      "SELECT id, goal_id FROM chat_runs ORDER BY started_at"
    )).all()
  assert rows == [("planned", "planned"), ("recovered", "recovered")]
  assert any(
    index["name"] == "ix_chat_runs_goal_id"
    for index in inspect(eng).get_indexes("chat_runs")
  )


def test_goal_identity_index_repair_preserves_recorded_0015_data(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'goal-index-repair.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with Session(eng) as session:
    session.add(create_chat(id="goal-chat", title="Goal", messages=[]))
    session.add(models.ChatRun(
      id="historical", root_run_id="historical", chat_id="goal-chat",
      status="completed", provider="codex", goal_objective="Ship",
      goal_id="preserve-existing-identity",
      started_at=datetime(2026, 8, 19),
    ))
    session.commit()
  with eng.begin() as conn:
    conn.execute(text("DROP INDEX ix_chat_runs_goal_id"))
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before(
      "0027_chat_run_goal_identity_index",
    ):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 8, 19)})

  run_migrations(eng)
  run_migrations(eng)

  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT goal_id FROM chat_runs WHERE id = 'historical'"
    )).scalar_one() == "preserve-existing-identity"
    assert conn.execute(text(
      "SELECT COUNT(*) FROM schema_migrations "
      "WHERE version = '0027_chat_run_goal_identity_index'"
    )).scalar_one() == 1
  assert any(
    index["name"] == "ix_chat_runs_goal_id"
    for index in inspect(eng).get_indexes("chat_runs")
  )


def test_agent_coordination_migration_copies_legacy_project_mail_once(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'agent-coordination.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with Session(eng) as session:
    session.add(models.Project(
      id="project-1", name="Project", project_type="blank",
      root_path="projects/project-1", template_snapshot_json={},
    ))
    session.add_all([
      create_chat(id="sender", title="Sender", messages=[], project_id="project-1"),
      create_chat(id="receiver", title="Receiver", messages=[], project_id="project-1"),
    ])
    session.flush()
    session.add(models.ProjectAgentMessage(
      id="legacy-message", project_id="project-1", from_chat_id="sender",
      to_chat_id="receiver", body="Preserve this note.",
      created_at=datetime(2026, 8, 31),
    ))
    session.commit()
  with eng.begin() as conn:
    conn.execute(text("DROP TABLE agent_coordination_messages"))
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0028_agent_coordination_rooms"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 8, 31)})

  run_migrations(eng)
  run_migrations(eng)

  assert {
    "project_agent_messages", "agent_coordination_messages",
  }.issubset(inspect(eng).get_table_names())
  assert {"send_id", "send_target_key"}.issubset({
    column["name"]
    for column in inspect(eng).get_columns("agent_coordination_messages")
  })
  assert {
    "ix_agent_coordination_room_created",
    "ix_agent_coordination_messages_from_chat_id",
    "ix_agent_coordination_messages_to_chat_id",
  }.issubset({
    index["name"]
    for index in inspect(eng).get_indexes("agent_coordination_messages")
  })
  retry_index = next(
    index
    for index in inspect(eng).get_indexes("agent_coordination_messages")
    if index["name"] == "uq_agent_coordination_run_send_target"
  )
  assert bool(retry_index["unique"]) is True
  assert retry_index["column_names"] == [
    "from_run_id", "send_id", "send_target_key",
  ]
  with eng.connect() as conn:
    rows = conn.execute(text(
      "SELECT id, room_kind, room_id, from_chat_id, to_chat_id, kind, body "
      "FROM agent_coordination_messages"
    )).mappings().all()
  assert rows == [{
    "id": "legacy-message",
    "room_kind": "project",
    "room_id": "project-1",
    "from_chat_id": "sender",
    "to_chat_id": "receiver",
    "kind": "note",
    "body": "Preserve this note.",
  }]


def test_goal_dismissal_migration_adds_nullable_chat_pointer(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'goal-dismissal.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE chats DROP COLUMN dismissed_goal_id"))
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0024_chat_goal_dismissal"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 8, 22)})

  run_migrations(eng)

  columns = {column["name"] for column in inspect(eng).get_columns("chats")}
  assert "dismissed_goal_id" in columns
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT COUNT(*) FROM schema_migrations "
      "WHERE version = '0024_chat_goal_dismissal'"
    )).scalar_one() == 1


def test_project_color_migration_adds_nullable_column_once(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'project-color.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE projects DROP COLUMN color"))
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0023_project_color"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 8, 25)})

  run_migrations(eng)
  run_migrations(eng)

  columns = {column["name"] for column in inspect(eng).get_columns("projects")}
  assert "color" in columns
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT COUNT(*) FROM schema_migrations "
      "WHERE version = '0023_project_color'"
    )).scalar_one() == 1


def test_active_chat_model_migrations_pin_lazy_drafts_and_scoped_rows(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  shared = data_dir / "shared"
  shared.mkdir(parents=True)
  (shared / "agent-settings.json").write_text(json.dumps({
    "model": "gpt-5.6-sol", "provider": "codex",
  }))
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'active-models.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  transcript = [
    {"role": "user", "content": "review"},
    {"role": "assistant", "content": "done"},
  ]
  with Session(eng) as session:
    session.add(models.Owner(
      username="owner", hashed_password="hash", provider="codex",
    ))
    session.add_all([
      create_chat(
        id="actual-claude", title="Autopilot", provider="claude",
        messages=transcript, agent_settings_json={"drawer_hidden": False},
      ),
      create_chat(
        id="pristine-owner-a", title="New chat", provider="claude",
        messages=[], agent_settings_json=None,
      ),
      create_chat(
        id="pristine-owner-b", title="New chat", provider="claude",
        messages=[], agent_settings_json={"effort": "high"},
      ),
      create_chat(
        id="empty-app", title="Panel", provider="claude", messages=[],
        created_by_app_id=7, agent_settings_json={"system_prompt": "Panel"},
      ),
      create_chat(
        id="hidden-internal", title="New chat", provider="claude", messages=[],
        agent_settings_json={"drawer_hidden": True},
      ),
      create_chat(
        id="live-owner", title="New chat", provider="claude", messages=[],
        live_assistant={"role": "assistant", "content": "working"},
        active_assistant_message_id="assistant-live",
        agent_settings_json=None,
      ),
      create_chat(
        id="question-owner", title="New chat", provider="claude", messages=[],
        pending_question_id="question-1", agent_settings_json=None,
      ),
      create_chat(
        id="linked-owner", title="New chat", provider="claude", messages=[],
        agent_settings_json=None,
      ),
      create_chat(
        id="snapshotted-owner", title="New chat", provider="claude", messages=[],
        system_prompt_snapshot_id="prompt-snapshot", agent_settings_json=None,
      ),
      create_chat(
        id="project-chat", title="New chat", provider="claude", messages=[],
        project_id="project-1", agent_settings_json=None,
      ),
      create_chat(
        id="legacy-codex", title="Old", provider="codex",
        messages=transcript, agent_settings_json={"effort": "high"},
      ),
      create_chat(
        id="explicit", title="Pinned", provider="codex", messages=transcript,
        agent_settings_json={"model": "gpt-5.5"},
      ),
      create_chat(
        id="deleted", title="Deleted", provider="codex", messages=transcript,
        agent_settings_json=None, deleted_at=datetime(2026, 8, 29),
      ),
      create_chat(
        id="malformed-settings", title="Broken", provider="claude",
        messages=transcript, agent_settings_json="{not-json",
      ),
    ])
    session.add(models.SystemPromptSnapshot(
      id="prompt-snapshot", content="frozen prompt",
    ))
    session.add(models.ChatSessionLink(
      provider="claude", session_id="historical-session", chat_id="linked-owner",
    ))
    session.add(models.ChatRun(
      id="actual-run", chat_id="actual-claude", status="completed",
      provider="claude", ended_at=datetime(2026, 8, 29),
      usage_json={
        "provider_model_usage": {
          "claude-haiku-4-5-20251001": {
            "inputTokens": 100, "outputTokens": 2,
          },
          "claude-opus-5[1m]": {
            "inputTokens": 10_000, "outputTokens": 500,
          },
        },
      },
    ))
    session.commit()
  _fill_previous_release_transcripts(eng)
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0037_explicit_active_chat_models"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 8, 29)})

  run_migrations(eng)
  with Session(eng) as session:
    actual = session.get(models.Chat, "actual-claude")
    pristine_a = session.get(models.Chat, "pristine-owner-a")
    pristine_b = session.get(models.Chat, "pristine-owner-b")
    empty_app = session.get(models.Chat, "empty-app")
    hidden = session.get(models.Chat, "hidden-internal")
    live = session.get(models.Chat, "live-owner")
    question = session.get(models.Chat, "question-owner")
    linked = session.get(models.Chat, "linked-owner")
    snapshotted = session.get(models.Chat, "snapshotted-owner")
    project = session.get(models.Chat, "project-chat")
    legacy = session.get(models.Chat, "legacy-codex")
    explicit = session.get(models.Chat, "explicit")
    deleted = session.get(models.Chat, "deleted")
    malformed = session.get(models.Chat, "malformed-settings")
    assert actual.agent_settings_json == {
      "drawer_hidden": False, "model": "claude-opus-5",
    }
    assert pristine_a.provider == "claude"
    assert pristine_a.agent_settings_json == {"model": "claude-opus-4-8"}
    assert pristine_b.provider == "claude"
    assert pristine_b.agent_settings_json == {
      "effort": "high", "model": "claude-opus-4-8",
    }
    assert empty_app.agent_settings_json == {
      "system_prompt": "Panel", "model": "claude-opus-4-8",
    }
    assert hidden.agent_settings_json == {
      "drawer_hidden": True, "model": "claude-opus-4-8",
    }
    assert live.agent_settings_json == {"model": "claude-opus-4-8"}
    assert question.agent_settings_json == {"model": "claude-opus-4-8"}
    assert linked.agent_settings_json == {"model": "claude-opus-4-8"}
    assert snapshotted.agent_settings_json == {"model": "claude-opus-4-8"}
    assert project.agent_settings_json == {"model": "claude-opus-4-8"}
    assert legacy.agent_settings_json == {
      "effort": "high", "model": "gpt-5.6-sol",
    }
    assert explicit.agent_settings_json == {"model": "gpt-5.5"}
    assert deleted.agent_settings_json is None
    assert malformed.agent_settings_json == "{not-json"
    assert {
      row.id: row.provider for row in session.query(models.Chat).all()
    } == {
      "actual-claude": "claude",
      "pristine-owner-a": "claude",
      "pristine-owner-b": "claude",
      "empty-app": "claude",
      "hidden-internal": "claude",
      "live-owner": "claude",
      "question-owner": "claude",
      "linked-owner": "claude",
      "snapshotted-owner": "claude",
      "project-chat": "claude",
      "legacy-codex": "codex",
      "explicit": "codex",
      "deleted": "codex",
      "malformed-settings": "claude",
    }

  with eng.begin() as conn:
    conn.execute(text(
      "DELETE FROM schema_migrations "
      "WHERE version = '0037_explicit_active_chat_models'"
    ))
  run_migrations(eng)
  with Session(eng) as session:
    assert session.get(models.Chat, "actual-claude").agent_settings_json == {
      "drawer_hidden": False, "model": "claude-opus-5",
    }
    assert session.get(models.Chat, "pristine-owner-a").agent_settings_json == {
      "model": "claude-opus-4-8",
    }


def test_active_chat_model_migration_never_reassigns_queued_provider_state(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  (data_dir / "shared").mkdir(parents=True)
  (data_dir / "shared" / "agent-settings.json").write_text(json.dumps({
    "model": "gpt-5.6-sol", "provider": "codex",
  }))
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'queued-chat.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with Session(eng) as session:
    session.add(models.Owner(
      username="owner", hashed_password="hash", provider="codex",
    ))
    session.add(create_chat(
      id="queued-claude", title="New chat", provider="claude", messages=[],
      pending_messages=[{"role": "user", "content": "queued"}],
      session_id="claude-session", agent_settings_json=None,
    ))
    session.add(models.ChatRun(
      id="queued-claude-run", chat_id="queued-claude", status="completed",
      provider="claude", ended_at=datetime(2026, 8, 29),
      usage_json={
        "provider_model_usage": {
          "claude-opus-4-8": {
            "inputTokens": 400, "outputTokens": 50,
          },
        },
      },
    ))
    session.commit()
  _fill_previous_release_transcripts(eng)
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0037_explicit_active_chat_models"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 8, 29)})

  run_migrations(eng)

  with Session(eng) as session:
    queued = session.get(models.Chat, "queued-claude")
    assert queued.provider == "claude"
    assert queued.agent_settings_json == {"model": "claude-opus-4-8"}
    assert queued.session_id == "claude-session"
    assert queued.pending_messages == [{"role": "user", "content": "queued"}]


def test_active_chat_model_migration_honors_unknown_picker_model_provider_pair(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  (data_dir / "shared").mkdir(parents=True)
  (data_dir / "shared" / "agent-settings.json").write_text(json.dumps({
    "model": "future-catalog-model", "provider": "codex",
  }))
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'unknown-model.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with Session(eng) as session:
    session.add(models.Owner(
      username="owner", hashed_password="hash", provider="claude",
    ))
    session.add(create_chat(
      id="codex-app-chat", title="Panel", provider="codex", messages=[],
      created_by_app_id=7, agent_settings_json=None,
    ))
    session.commit()
  _fill_previous_release_transcripts(eng)
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0037_explicit_active_chat_models"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 8, 29)})

  run_migrations(eng)

  with Session(eng) as session:
    chat = session.get(models.Chat, "codex-app-chat")
    assert chat.provider == "codex"
    assert chat.agent_settings_json == {"model": "future-catalog-model"}


def test_post_explicit_model_repair_pins_all_later_gaps_without_provider_handoff(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  (data_dir / "shared").mkdir(parents=True)
  (data_dir / "shared" / "agent-settings.json").write_text(json.dumps({
    "model": "gpt-5.6-sol", "provider": "codex",
  }))
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'post-explicit-model-gaps.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with Session(eng) as session:
    session.add(models.Owner(
      username="owner", hashed_password="hash", provider="codex",
    ))
    session.add_all([
      create_chat(
        id="lazy-claude-a", title="New chat", provider="claude",
        messages=[], agent_settings_json=None,
      ),
      create_chat(
        id="lazy-claude-b", title="New chat", provider="claude",
        messages=[], agent_settings_json={"effort": "high"},
      ),
      create_chat(
        id="queued-claude", title="New chat", provider="claude", messages=[],
        pending_messages=[{"role": "user", "content": "queued"}],
        session_id="claude-session", agent_settings_json=None,
      ),
      create_chat(
        id="actual-claude", title="Used", provider="claude",
        messages=[{"role": "user", "content": "review"}],
        agent_settings_json={"drawer_hidden": False},
      ),
      create_chat(
        id="codex-app", title="Panel", provider="codex", messages=[],
        created_by_app_id=7, agent_settings_json={"system_prompt": "Panel"},
      ),
      create_chat(
        id="explicit", title="Pinned", provider="codex", messages=[],
        agent_settings_json={"model": "gpt-5.5"},
      ),
      create_chat(
        id="deleted", title="Deleted", provider="codex", messages=[],
        agent_settings_json=None, deleted_at=datetime(2026, 8, 29),
      ),
    ])
    session.add(models.ChatRun(
      id="actual-run", chat_id="actual-claude", status="completed",
      provider="claude", ended_at=datetime(2026, 8, 29),
      usage_json={
        "provider_model_usage": {
          "claude-opus-5[1m]": {
            "inputTokens": 20_000, "outputTokens": 500,
          },
        },
      },
    ))
    session.commit()
  _fill_previous_release_transcripts(eng)
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0038_repair_active_chat_model_gaps"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 8, 29)})

  run_migrations(eng)

  with Session(eng) as session:
    lazy_a = session.get(models.Chat, "lazy-claude-a")
    lazy_b = session.get(models.Chat, "lazy-claude-b")
    queued = session.get(models.Chat, "queued-claude")
    actual = session.get(models.Chat, "actual-claude")
    app_chat = session.get(models.Chat, "codex-app")
    explicit = session.get(models.Chat, "explicit")
    deleted = session.get(models.Chat, "deleted")
    assert lazy_a.provider == "claude"
    assert lazy_a.agent_settings_json == {"model": "claude-opus-4-8"}
    assert lazy_b.provider == "claude"
    assert lazy_b.agent_settings_json == {
      "effort": "high", "model": "claude-opus-4-8",
    }
    assert queued.provider == "claude"
    assert queued.agent_settings_json == {"model": "claude-opus-4-8"}
    assert queued.pending_messages == [{"role": "user", "content": "queued"}]
    assert queued.session_id == "claude-session"
    assert actual.agent_settings_json == {
      "drawer_hidden": False, "model": "claude-opus-5",
    }
    assert app_chat.agent_settings_json == {
      "system_prompt": "Panel", "model": "gpt-5.6-sol",
    }
    assert explicit.agent_settings_json == {"model": "gpt-5.5"}
    assert deleted.agent_settings_json is None
    assert {
      row.id: row.provider for row in session.query(models.Chat).all()
    } == {
      "lazy-claude-a": "claude",
      "lazy-claude-b": "claude",
      "queued-claude": "claude",
      "actual-claude": "claude",
      "codex-app": "codex",
      "explicit": "codex",
      "deleted": "codex",
    }

  run_migrations(eng)
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT COUNT(*) FROM schema_migrations "
      "WHERE version = '0038_repair_active_chat_model_gaps'"
    )).scalar_one() == 1


def test_post_explicit_model_repair_preserves_only_genuine_first_install_chat(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  (data_dir / "shared").mkdir(parents=True)
  (data_dir / "shared" / "agent-settings.json").write_text("{}")
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'post-explicit-model-first-chat.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with Session(eng) as session:
    session.add(models.Owner(
      username="owner", hashed_password="hash", provider="claude",
    ))
    session.add(create_chat(
      id="first-chat", title="New chat", provider="claude",
      messages=[], agent_settings_json=None,
    ))
    session.commit()
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0038_repair_active_chat_model_gaps"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 8, 29)})

  run_migrations(eng)

  with Session(eng) as session:
    assert session.get(models.Chat, "first-chat").agent_settings_json is None


def test_failed_migration_is_not_recorded_and_can_retry(tmp_path, monkeypatch):
  eng = create_engine(f"sqlite:///{tmp_path / 'migration-retry.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps (id INTEGER PRIMARY KEY, name VARCHAR(255))"
    ))
  attempts = 0

  def fail_once(_eng):
    nonlocal attempts
    attempts += 1
    raise RuntimeError("interrupted migration")

  monkeypatch.setattr(
    migrations,
    "_SCHEMA_MIGRATIONS",
    (("9000_retry_contract", fail_once),),
  )

  with pytest.raises(RuntimeError, match="interrupted migration"):
    run_migrations(eng)
  assert schema_migration_history(eng) == []
  with pytest.raises(RuntimeError, match="interrupted migration"):
    run_migrations(eng)
  assert attempts == 2


def test_result_incorporation_migration_preserves_unknown_history(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'result-incorporation.db'}")
  _create_schema_with_historical_goal_snapshots(eng)
  with Session(eng) as session:
    app = models.App(
      slug="incorporation-migration", source_dir="/tmp/incorporation",
      name="Incorporation", description="", jsx_source="",
    )
    session.add(app)
    session.flush()
    session.add_all([
      create_chat(id="incorporation-parent", messages=[]),
      create_chat(
        id="incorporation-child", messages=[], created_by_app_id=app.id,
      ),
    ])
    session.flush()
    session.add(models.Delegation(
      id="incorporation-history", app_id=app.id,
      parent_chat_id="incorporation-parent", parent_root_run_id="root",
      task_key="history", child_chat_id="incorporation-child",
      provider="claude", scope="read", cwd="/tmp",
      prompt_sha256="0" * 64, notify_parent_on_complete=False,
    ))
    session.commit()
  with eng.begin() as conn:
    # The pre-0048 shape: a historical delivery timestamp, no incorporation.
    conn.execute(text(
      "ALTER TABLE delegations ADD COLUMN parent_woken_at DATETIME NULL"
    ))
    conn.execute(text(
      "UPDATE delegations SET parent_woken_at = '2026-09-09 00:00:00'"
    ))
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before(
      "0048_delegation_result_incorporation",
    ):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 9, 9)})

  run_migrations(eng)
  run_migrations(eng)

  column = next(
    item for item in inspect(eng).get_columns("delegations")
    if item["name"] == "result_incorporated_at"
  )
  assert column["nullable"] is True
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT result_incorporated_at FROM delegations "
      "WHERE id = 'incorporation-history'"
    )).scalar_one() is None
    assert conn.execute(text(
      "SELECT COUNT(*) FROM schema_migrations "
      "WHERE version = '0048_delegation_result_incorporation'"
    )).scalar_one() == 1


def test_result_identity_migration_marks_the_delivered_result_by_child_run(
  tmp_path,
):
  """0071 turns delivery timestamps into the child run they delivered.

  A set timestamp covered the helper's latest child run (message_agent
  cleared it on every follow-up); an unset one leaves the result owed. Source
  work delivered before any child run is marked settled-before-start.
  """
  eng = create_engine(f"sqlite:///{tmp_path / 'result-identity.db'}")
  models.Base.metadata.create_all(eng)
  with Session(eng) as session:
    app = models.App(
      slug="result-identity", source_dir="/tmp/result-identity",
      name="Result identity", description="", jsx_source="",
    )
    session.add(app)
    session.flush()
    session.add(create_chat(id="identity-parent", messages=[]))
    for name in ("delivered", "incorporated", "owed", "prestart"):
      session.add(create_chat(
        id=f"identity-{name}", messages=[], created_by_app_id=app.id,
      ))
      session.flush()
      session.add(models.Delegation(
        id=f"delegation-{name}", app_id=app.id,
        parent_chat_id="identity-parent", parent_root_run_id="root",
        task_key=name, child_chat_id=f"identity-{name}",
        provider="claude", scope="read", cwd="/tmp",
        prompt_sha256="0" * 64, notify_parent_on_complete=True,
      ))
      for index in range(0 if name == "prestart" else 2):
        session.add(models.ChatRun(
          id=f"{name}-run-{index}", chat_id=f"identity-{name}",
          status="completed", provider="claude",
          started_at=datetime(2026, 9, 9, 10, index),
        ))
    session.commit()
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE delegations DROP COLUMN delivered_run_id"
    ))
    conn.execute(text(
      "ALTER TABLE delegations DROP COLUMN incorporated_run_id"
    ))
    conn.execute(text(
      "ALTER TABLE delegations ADD COLUMN parent_woken_at DATETIME NULL"
    ))
    conn.execute(text(
      "ALTER TABLE delegations ADD COLUMN result_incorporated_at DATETIME NULL"
    ))
    conn.execute(text(
      "UPDATE delegations SET parent_woken_at = '2026-09-09 11:00:00' "
      "WHERE id IN ("
      "'delegation-delivered', 'delegation-incorporated', 'delegation-prestart'"
      ")"
    ))
    conn.execute(text(
      "UPDATE delegations SET result_incorporated_at = '2026-09-09 11:00:00' "
      "WHERE id = 'delegation-incorporated'"
    ))
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before(
      "0071_delegation_result_identity",
    ):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :at)"
      ), {"v": version, "at": datetime(2026, 9, 9)})

  run_migrations(eng)
  run_migrations(eng)

  with eng.connect() as conn:
    marks = {
      row[0]: (row[1], row[2]) for row in conn.execute(text(
        "SELECT id, delivered_run_id, incorporated_run_id FROM delegations"
      ))
    }
  assert marks == {
    "delegation-delivered": ("delivered-run-1", None),
    "delegation-incorporated": ("incorporated-run-1", "incorporated-run-1"),
    "delegation-owed": (None, None),
    "delegation-prestart": ("settled-before-start", None),
  }


def test_compatibility_cutover_normalizes_notification_links(tmp_path, monkeypatch):
  from sqlalchemy import create_engine
  from sqlalchemy.orm import Session
  from app import models, schema_migrations

  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  eng = create_engine(f"sqlite:///{tmp_path / 'cutover-links.db'}")
  models.Base.metadata.create_all(eng)
  with Session(eng) as db:
    db.add(models.Owner(id=1, username="owner", hashed_password="x"))
    rows = (
      ("legacy-links", "/app/42", "/chat/c-1"),
      ("shell-no-slash", "/shell?intent=open&app=artifacts", "/shell/?intent=open&app=pages"),
      ("shell-chat", "/shell?chat=c-3&intent=open", "/shell/?chat=c-3&intent=open"),
      ("shell-slash", "/shell/?x=1&app=artifacts&intent=show", "/shell/?x=1&app=pages&intent=show"),
      ("same-origin", "https://mobius.test/app/7", "https://mobius.test/shell/?app=7"),
      ("cross-origin", "https://elsewhere.test/chat/c_2", "https://elsewhere.test/shell/?chat=c_2"),
    )
    for notification_id, target, action_target in rows:
      db.add(models.Notification(
        id=notification_id, owner_id=1, source_type="system",
        title="done", target=target,
        actions=[{"action": "open", "title": "Open", "target": action_target}],
      ))
    db.commit()

  schema_migrations._normalize_compatibility_cutover_data(eng)
  schema_migrations._normalize_compatibility_cutover_data(eng)

  with Session(eng) as db:
    expected = {
      "legacy-links": ("/shell/?app=42", "/shell/?chat=c-1"),
      "shell-no-slash": ("/shell/?intent=open&app=pages", "/shell/?intent=open&app=pages"),
      "shell-chat": ("/shell/?chat=c-3&intent=open", "/shell/?chat=c-3&intent=open"),
      "shell-slash": ("/shell/?x=1&app=pages&intent=show", "/shell/?x=1&app=pages&intent=show"),
      "same-origin": ("https://mobius.test/shell/?app=7", "https://mobius.test/shell/?app=7"),
      # Origin is retained, so the current parser continues rejecting this
      # link rather than accidentally turning it into a local navigation.
      "cross-origin": ("https://elsewhere.test/shell/?chat=c_2", "https://elsewhere.test/shell/?chat=c_2"),
    }
    for notification_id, (target, action_target) in expected.items():
      row = db.get(models.Notification, notification_id)
      assert row.target == target
      assert row.actions[0]["target"] == action_target


def test_retired_app_identity_migration_uses_custom_sqlite_url(tmp_path, monkeypatch):
  from sqlalchemy import create_engine
  from sqlalchemy.orm import Session
  from app import models, schema_migrations

  data_dir = tmp_path / "custom-data"
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'configured-elsewhere.db'}")
  models.Base.metadata.create_all(eng)
  with Session(eng) as db:
    db.add(models.App(
      id=91, slug="mind", name="Mind",
      source_dir=str(data_dir / "apps" / "mind"),
    ))
    db.commit()

  schema_migrations._rename_retired_app_identities(eng)
  schema_migrations._rename_retired_app_identities(eng)

  with Session(eng) as db:
    row = db.get(models.App, 91)
    assert row.slug == "memory"
    assert row.name == "Memory"
    assert row.source_dir == str(data_dir / "apps" / "memory")


def test_project_declaration_cutover_preserves_roots_and_retires_copy_behavior(
  tmp_path,
):
  eng = create_engine(f"sqlite:///{tmp_path / 'projects.db'}")
  models.Base.metadata.create_all(eng)
  root = tmp_path / "data" / "projects" / "copy"
  root.mkdir(parents=True)
  source = root / "main.tex"
  source.write_text("owner source", encoding="utf-8")
  legacy_template = {
    "key": "latex:document",
    "imported_from": {"kind": "artifact", "id": "old-page"},
    "previews": [{
      "id": "document", "name": "Document", "kind": "pdf", "path": "main.pdf",
    }],
  }
  with Session(eng) as db:
    db.add_all([
      models.Project(
        id="copy", name="Preserved copy", project_type="latex:document",
        root_path=str(root), template_snapshot_json=legacy_template,
        artifacts_json=[{
          "id": "document", "name": "Document", "builder": "latex",
          "source": "main.tex", "status": "ok",
        }],
      ),
      models.Project(
        id="linked", name="Linked", project_type="latex:document",
        root_path=str(tmp_path / "linked"),
        template_snapshot_json={
          **legacy_template,
          "imported_from": {
            "kind": "artifact", "id": "current-page", "management": "linked",
          },
        },
      ),
      models.Project(
        id="app", name="App", project_type="app",
        root_path=str(tmp_path / "app"),
        template_snapshot_json={
          "previews": [{
            "id": "app", "name": "App", "kind": "html", "path": "index.jsx",
          }],
        },
        artifacts_json=[{
          "id": "app", "name": "App", "builder": "app",
          "source": "index.jsx", "status": "idle",
        }],
      ),
    ])
    db.commit()

  migrations._make_project_artifacts_declarative(eng)
  migrations._make_project_artifacts_declarative(eng)

  with Session(eng) as db:
    copied = db.get(models.Project, "copy")
    assert copied.root_path == str(root)
    assert "imported_from" not in copied.template_snapshot_json
    assert copied.template_snapshot_json["previews"] == [{
      "id": "document", "name": "Document",
      "source": "main.tex", "builder": "latex",
    }]
    assert copied.template_snapshot_json["artifact_types"] == [{
      "id": "latex", "name": "PDF", "extensions": ["tex"],
      "preview": "pdf", "script": "project-builder.sh",
      "output": "{stem}.pdf",
    }]
    assert copied.artifacts_json == [{
      "id": "document", "name": "Document", "builder": "latex",
      "source": "main.tex", "status": "ok", "type_name": "PDF",
      "preview": "pdf", "output_rel": "artifacts/document/output/main.pdf",
      "log_rel": "artifacts/document/build.log",
    }]
    linked = db.get(models.Project, "linked")
    assert linked.template_snapshot_json["imported_from"] == {
      "kind": "artifact", "id": "current-page", "management": "linked",
    }
    assert linked.template_snapshot_json["previews"] == [{
      "id": "document", "name": "Document",
      "source": "main.tex", "builder": "latex",
    }]
    app = db.get(models.Project, "app")
    assert app.template_snapshot_json["previews"] == [{
      "id": "app", "name": "App", "source": "index.jsx", "builder": "app",
    }]
    assert app.artifacts_json[0]["type_name"] == "App"
    assert app.artifacts_json[0]["preview"] == "html"
    assert app.artifacts_json[0]["output_rel"] == "artifacts/app/output/index.html"
  assert source.read_text(encoding="utf-8") == "owner source"


def test_retired_app_identity_conflict_preserves_both_rows_and_ledger(tmp_path):
  from sqlalchemy import create_engine
  from sqlalchemy.orm import Session
  from app import models, schema_migrations

  eng = create_engine(f"sqlite:///{tmp_path / 'identity-conflict.db'}")
  models.Base.metadata.create_all(eng)
  with Session(eng) as db:
    db.add_all([
      models.App(id=81, slug="mind", name="Mind", source_dir="/old/mind"),
      models.App(id=82, slug="memory", name="Memory", source_dir="/new/memory"),
    ])
    db.commit()
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE schema_migrations (version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in _migration_versions_before("0054_retired_app_identities"):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, :at)"
      ), {"version": version, "at": datetime.now(UTC).replace(tzinfo=None)})

  with pytest.raises(RuntimeError, match="both 'mind' and 'memory'"):
    schema_migrations.run_migrations(eng)

  with eng.connect() as conn:
    assert set(conn.execute(text(
      "SELECT slug FROM apps WHERE slug IN ('mind', 'memory')"
    )).scalars()) == {"mind", "memory"}
    assert conn.execute(text(
      "SELECT 1 FROM schema_migrations WHERE version = '0054_retired_app_identities'"
    )).first() is None


def test_model_selection_id_migration_updates_active_choices_only(
  tmp_path, monkeypatch,
):
  """0056 updates every reusable selection without rewriting history/data."""
  data_dir = tmp_path / "data"
  settings_path = data_dir / "shared" / "agent-settings.json"
  settings_path.parent.mkdir(parents=True)
  settings_path.write_text(json.dumps({
    "model": "claude-opus-4-5-20251001",
    "future_setting": {"keep": True},
    "background_agents": {
      "providers": [
        {
          "provider": "claude",
          "model": "claude-sonnet-4-5-20251001",
          "effort": "high",
        },
        {"provider": "claude", "model": "claude-future-9"},
        "malformed-provider-row",
      ],
      "keep": "sibling",
    },
  }, indent=2) + "\n")
  monkeypatch.setenv("DATA_DIR", str(data_dir))

  eng = create_engine(f"sqlite:///{tmp_path / 'model-cutover.db'}")
  models.Base.metadata.create_all(eng)
  with Session(eng) as session:
    app = models.App(
      name="Migration owner", slug="migration-owner",
      source_dir=str(data_dir / "apps" / "migration-owner"),
    )
    owner = models.Owner(
      id=1, username="owner", hashed_password="unused",
      model_prefs_json={
        "hidden_ids": [
          "claude-opus-4-7-20251215",
          "claude-opus-4-7",
          "claude-future-9",
          "claude-future-9",
        ],
        "keep": {"sibling": True},
      },
    )
    parent = create_chat(
      id="model-parent", title="Parent", messages=[],
      agent_settings_json={
        "model": "claude-opus-4-5-20251001", "effort": "medium",
      },
    )
    child = create_chat(
      id="model-child", title="Child", messages=[],
      agent_settings_json={"model": "claude-future-9"},
    )
    deleted = create_chat(
      id="model-deleted", title="Deleted", messages=[],
      deleted_at=datetime(2026, 9, 1),
      agent_settings_json={
        "model": "claude-sonnet-4-7-20251215", "keep": "history",
      },
    )
    malformed = create_chat(
      id="model-malformed", title="Malformed", messages=[],
      agent_settings_json=["not", "a", "mapping"],
    )
    session.add_all([app, owner, parent, child, deleted, malformed])
    session.flush()
    session.add(models.Delegation(
      id="model-delegation", app_id=app.id,
      parent_chat_id=parent.id, parent_root_run_id="root",
      task_key="migration", child_chat_id=child.id, provider="claude",
      model="claude-opus-4-6-20251015", scope="read", cwd="/data",
      prompt_sha256="d" * 64,
    ))
    session.commit()

  migrations._migrate_model_selection_ids(eng)
  migrations._migrate_model_selection_ids(eng)

  migrated_settings = json.loads(settings_path.read_text())
  assert migrated_settings == {
    "model": "claude-opus-4-5-20251101",
    "future_setting": {"keep": True},
    "background_agents": {
      "providers": [
        {
          "provider": "claude",
          "model": "claude-sonnet-4-5-20250929",
          "effort": "high",
        },
        {"provider": "claude", "model": "claude-future-9"},
        "malformed-provider-row",
      ],
      "keep": "sibling",
    },
  }
  with Session(eng) as session:
    assert session.get(models.Owner, 1).model_prefs_json == {
      "hidden_ids": [
        "claude-opus-4-7", "claude-future-9", "claude-future-9",
      ],
      "keep": {"sibling": True},
    }
    assert session.get(models.Chat, "model-parent").agent_settings_json == {
      "model": "claude-opus-4-5-20251101", "effort": "medium",
    }
    assert session.get(models.Chat, "model-child").agent_settings_json == {
      "model": "claude-future-9",
    }
    assert session.get(models.Chat, "model-deleted").agent_settings_json == {
      "model": "claude-sonnet-4-6", "keep": "history",
    }
    assert session.get(models.Chat, "model-malformed").agent_settings_json == [
      "not", "a", "mapping",
    ]
    assert session.get(models.Delegation, "model-delegation").model == (
      "claude-opus-4-6"
    )


def test_legacy_project_cutover_never_links_chat_to_deleted_project(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'legacy-deleted-project.db'}")
  models.Base.metadata.create_all(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE projects ADD COLUMN legacy_source_json JSON NULL"))
  with Session(eng) as db:
    app = models.App(
      name="Web Studio", description="", jsx_source="", slug="webstudio",
      source_dir=str(data_dir / "apps" / "webstudio"),
    )
    chat = create_chat(id="legacy-live-chat", title="Live", messages=[])
    db.add_all([app, chat])
    db.commit()
    db.refresh(app)
    app_id = app.id
  root = data_dir / "apps" / str(app_id) / "files"
  root.mkdir(parents=True)
  (data_dir / "apps" / str(app_id) / "chat_id.json").write_text(
    json.dumps({"id": "legacy-live-chat"}), encoding="utf-8",
  )
  with eng.begin() as conn:
    conn.execute(text(
      "INSERT INTO projects "
      "(id, name, project_type, root_path, source_app_id, "
      "template_snapshot_json, deleted_at, created_at, updated_at) "
      "VALUES ('deleted-project', 'Deleted', 'webstudio:web-app', :root, "
      ":app_id, '{}', :deleted_at, :deleted_at, :deleted_at)"
    ), {
      "root": f"apps/{app_id}/files", "app_id": app_id,
      "deleted_at": datetime(2026, 9, 1),
    })

  migrations._materialize_legacy_projects(eng)

  with Session(eng) as db:
    assert db.get(models.Chat, "legacy-live-chat").project_id is None
    assert db.get(models.Project, "deleted-project").deleted_at is not None
  assert "legacy_source_json" not in {
    column["name"] for column in inspect(eng).get_columns("projects")
  }


def test_legacy_project_cutover_retries_declared_missing_root(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'legacy-missing-root.db'}")
  models.Base.metadata.create_all(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE projects ADD COLUMN legacy_source_json JSON NULL"))
  with Session(eng) as db:
    app = models.App(
      name="Web Studio", description="", jsx_source="", slug="webstudio",
      source_dir=str(data_dir / "apps" / "webstudio"),
    )
    db.add(app)
    db.commit()
    db.refresh(app)
    app_id = app.id
  storage = data_dir / "apps" / str(app_id)
  storage.mkdir(parents=True)
  (storage / "projects.json").write_text(
    json.dumps([{"id": "missing", "name": "Keep me"}]), encoding="utf-8",
  )

  with pytest.raises(RuntimeError, match="declared legacy Project root is unavailable"):
    migrations._materialize_legacy_projects(eng)
  assert "legacy_source_json" in {
    column["name"] for column in inspect(eng).get_columns("projects")
  }
  with eng.connect() as conn:
    assert conn.execute(text("SELECT COUNT(*) FROM projects")).scalar_one() == 0

  (storage / "projects" / "missing" / "files").mkdir(parents=True)
  migrations._materialize_legacy_projects(eng)
  with eng.connect() as conn:
    assert conn.execute(text("SELECT name FROM projects")).scalar_one() == "Keep me"
  assert "legacy_source_json" not in {
    column["name"] for column in inspect(eng).get_columns("projects")
  }


def test_legacy_project_cutover_does_not_retire_unreadable_metadata(
  tmp_path, monkeypatch,
):
  data_dir = tmp_path / "data"
  monkeypatch.setenv("DATA_DIR", str(data_dir))
  eng = create_engine(f"sqlite:///{tmp_path / 'legacy-unreadable.db'}")
  models.Base.metadata.create_all(eng)
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE projects ADD COLUMN legacy_source_json JSON NULL"))
  with Session(eng) as db:
    app = models.App(
      name="LaTeX", description="", jsx_source="", slug="latex",
      source_dir=str(data_dir / "apps" / "latex"),
    )
    db.add(app)
    db.commit()
    db.refresh(app)
    app_id = app.id
  metadata = data_dir / "apps" / str(app_id) / "projects.json"
  metadata.parent.mkdir(parents=True)
  metadata.write_text("[]", encoding="utf-8")
  original_read_text = Path.read_text

  def fail_metadata(path, *args, **kwargs):
    if path == metadata:
      raise PermissionError("temporarily unavailable")
    return original_read_text(path, *args, **kwargs)

  monkeypatch.setattr(Path, "read_text", fail_metadata)
  with pytest.raises(RuntimeError, match="metadata is unreadable"):
    migrations._materialize_legacy_projects(eng)
  assert "legacy_source_json" in {
    column["name"] for column in inspect(eng).get_columns("projects")
  }


def test_recovery_control_migration_is_nullable_idempotent_and_preserves_runs(tmp_path):
  from app.schema_migrations import _add_chat_run_continuation_control

  eng = create_engine(f"sqlite:///{tmp_path / 'recovery-control.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE chat_runs (id TEXT PRIMARY KEY, status TEXT)"))
    conn.execute(text("INSERT INTO chat_runs VALUES ('old-run', 'running')"))
  _add_chat_run_continuation_control(eng)
  _add_chat_run_continuation_control(eng)
  columns = {column["name"]: column for column in inspect(eng).get_columns("chat_runs")}
  assert columns["continuation_json"]["nullable"]
  with eng.connect() as conn:
    assert conn.execute(text("SELECT id, status, continuation_json FROM chat_runs")).one() == (
      "old-run", "running", None,
    )


def test_inkling_is_renamed_to_evolve_wherever_a_model_is_saved(
  tmp_path, monkeypatch,
):
  """The model service renamed Evolve; saved choices follow exactly once."""
  import json as _json
  from sqlalchemy import text
  from app.schema_migrations import _rename_inkling_to_evolve

  shared = tmp_path / "shared"
  shared.mkdir()
  (shared / "agent-settings.json").write_text(_json.dumps({
    "model": "inkling",
    "background_agents": {"providers": [
      {"provider": "mobius", "model": "inkling"},
      {"provider": "codex", "model": "gpt-5.6-terra"},
    ]},
  }))
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  eng = create_engine(f"sqlite:///{tmp_path / 'rename.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE chats (id TEXT PRIMARY KEY, agent_settings_json JSON)"))
    conn.execute(text("CREATE TABLE delegations (id TEXT PRIMARY KEY, model TEXT)"))
    conn.execute(text("INSERT INTO delegations VALUES ('h1', 'inkling'), ('h2', 'spark')"))
    for chat_id, value in (
      ("a", {"model": "inkling", "effort": "low"}),
      ("b", {"model": "spark"}),
      ("c", {"model": "claude-opus-4-8", "note": "inkling"}),
    ):
      conn.execute(text("INSERT INTO chats VALUES (:id, :v)"), {"id": chat_id, "v": _json.dumps(value)})

  _rename_inkling_to_evolve(eng)
  _rename_inkling_to_evolve(eng)

  with eng.begin() as conn:
    stored = dict(conn.execute(text("SELECT id, agent_settings_json FROM chats")).fetchall())
  assert _json.loads(stored["a"]) == {"model": "evolve", "effort": "low"}
  assert _json.loads(stored["b"]) == {"model": "spark"}
  assert _json.loads(stored["c"]) == {"model": "claude-opus-4-8", "note": "inkling"}
  with eng.begin() as conn:
    helpers = dict(conn.execute(text("SELECT id, model FROM delegations")).fetchall())
  assert helpers == {"h1": "evolve", "h2": "spark"}
  assert _json.loads((shared / "agent-settings.json").read_text()) == {
    "model": "evolve",
    "background_agents": {"providers": [
      {"provider": "mobius", "model": "evolve"},
      {"provider": "codex", "model": "gpt-5.6-terra"},
    ]},
  }


def test_delegation_goal_task_keeps_existing_name_links(tmp_path):
  """0070 adds the recorded plan-task link; old helpers keep their name link.

  The backfill runs only with the column it adds, so a repeat never files a
  newer, deliberately unfiled helper under a task by name.
  """
  from app.schema_migrations import _add_delegation_goal_task

  eng = create_engine(f"sqlite:///{tmp_path / 'delegation-goal-task.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE delegations (id VARCHAR(64) PRIMARY KEY, "
      "task_key VARCHAR(128) NOT NULL)"
    ))
    conn.execute(text(
      "INSERT INTO delegations (id, task_key) VALUES ('old', 'audit')"
    ))

  _add_delegation_goal_task(eng)
  with eng.begin() as conn:
    conn.execute(text(
      "INSERT INTO delegations (id, task_key, goal_task_id) "
      "VALUES ('new', 'review-helper', NULL)"
    ))
  _add_delegation_goal_task(eng)

  with eng.connect() as conn:
    links = dict(conn.execute(text(
      "SELECT id, goal_task_id FROM delegations"
    )).all())
  assert links == {"old": "audit", "new": None}


def test_retired_write_journal_tables_are_dropped_idempotently(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'write-journal.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE chats (id VARCHAR(64) PRIMARY KEY)"))
    conn.execute(text("CREATE TABLE chat_runs (id VARCHAR(64) PRIMARY KEY)"))
  migrations._add_agent_write_journal(eng)
  migrations._drop_agent_write_journal(eng)
  migrations._drop_agent_write_journal(eng)
  tables = set(inspect(eng).get_table_names())
  assert not {"agent_write_streams", "agent_write_intents"} & tables
  assert {"chats", "chat_runs"} <= tables


def test_work_claim_text_widens_postgres_columns_and_skips_sqlite(monkeypatch):
  import sqlalchemy

  statements = []

  class RecordingEngine:
    dialect = SimpleNamespace(name="postgresql")

    def begin(self):
      return self

    def __enter__(self):
      return self

    def __exit__(self, *_args):
      return False

    def execute(self, statement):
      statements.append(str(statement))

  monkeypatch.setattr(sqlalchemy, "inspect", lambda _eng: SimpleNamespace(
    get_table_names=lambda: ["agent_work_claims"]))
  migrations._widen_work_claim_text(RecordingEngine())
  assert statements == [
    f"ALTER TABLE agent_work_claims ALTER COLUMN {column} TYPE TEXT"
    for column in ("summary", "takeover_reason", "outcome")
  ]
  statements.clear()
  RecordingEngine.dialect = SimpleNamespace(name="sqlite")
  migrations._widen_work_claim_text(RecordingEngine())
  assert statements == []


def test_shared_peer_note_bodies_migration_is_additive_and_idempotent(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'shared-bodies.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE agent_coordination_messages (id VARCHAR(64) PRIMARY KEY, body TEXT NOT NULL)"
    ))
    conn.execute(text("INSERT INTO agent_coordination_messages VALUES ('old', 'Old body')"))
  migrations._add_shared_peer_note_bodies(eng)
  migrations._add_shared_peer_note_bodies(eng)
  inspector = inspect(eng)
  assert "agent_coordination_note_bodies" in inspector.get_table_names()
  assert "body_id" in {c["name"] for c in inspector.get_columns("agent_coordination_messages")}
  with eng.connect() as conn:
    assert conn.execute(text(
      "SELECT body, body_id FROM agent_coordination_messages"
    )).one() == ("Old body", None)


def test_existing_channels_keep_copying_notifications_after_the_feeds_upgrade(tmp_path):
  """A channel made before feeds existed keeps copying notifications and does
  not start accepting posts; a crash retry of the migration changes nothing."""
  db_path = tmp_path / "channel-feeds.db"
  with sqlite3.connect(db_path) as connection:
    connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
    # The channel table as the previous release created it.
    connection.executescript(
      "CREATE TABLE notification_channels ("
      "id VARCHAR(64) PRIMARY KEY, owner_id INTEGER NOT NULL, kind VARCHAR(16) NOT NULL, "
      "label VARCHAR(80) NOT NULL, url_encrypted TEXT NOT NULL, url_hint VARCHAR(200) NOT NULL, "
      "app_ids JSON, include_body BOOLEAN NOT NULL, created_at DATETIME NOT NULL, "
      "last_sent_at DATETIME, last_error VARCHAR(300));"
      "INSERT INTO notification_channels (id, owner_id, kind, label, url_encrypted, url_hint, "
      "include_body, created_at) VALUES ('earlier', 1, 'slack', 'Slack', 'x', 'h', 0, "
      "'2026-11-01 00:00:00');"
    )
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  migrations._add_channel_feeds(eng)  # Idempotent on a crash retry.

  assert "0109_channel_feeds" in {row["version"] for row in schema_migration_history(eng)}
  assert migrations.mapped_schema_gaps(eng) == []
  with eng.connect() as conn:
    row = conn.execute(text(
      "SELECT copy_notifications, accept_posts FROM notification_channels WHERE id = 'earlier'"
    )).one()
  assert tuple(row) == (1, 0)
  eng.dispose()


def test_project_trust_upgrade_pins_imported_repositories_and_trusts_none(tmp_path):
  """Every project with a past member stays confined after the upgrade, and a
  repository imported from GitHub keeps the owner/name it was imported from
  as its pinned repository; a crash retry changes nothing."""
  eng = create_engine(f"sqlite:///{tmp_path / 'project-trust.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE projects (id VARCHAR(64) PRIMARY KEY, name VARCHAR(256) NOT NULL, "
      "project_type VARCHAR(128) NOT NULL, root_path VARCHAR(1024) NOT NULL, "
      "template_snapshot_json JSON NOT NULL)"
    ))
    for project_id, kind, template in (
      ("imported", "github:repository", {"repository": {"slug": "owner/app"}}),
      ("odd", "github:repository", {"repository": {"slug": "not a repository"}}),
      ("blank", "blank", {"repository": {"slug": "owner/ignored"}}),
    ):
      conn.execute(text(
        "INSERT INTO projects (id, name, project_type, root_path, template_snapshot_json) "
        "VALUES (:id, :id, :kind, :id, :template)"
      ), {"id": project_id, "kind": kind, "template": json.dumps(template)})

  migrations._add_project_trust_and_repository(eng)
  migrations._add_project_trust_and_repository(eng)

  with eng.connect() as conn:
    rows = dict(conn.execute(text(
      "SELECT id, github_repository FROM projects WHERE trusted_at IS NULL"
    )).all())
  assert rows == {"imported": "owner/app", "odd": None, "blank": None}


def test_embed_delegation_lineage_columns_added_idempotently(tmp_path):
  """An existing chat_embed_grants table gains the nullable agent-lineage and
  acceptance columns; old rows read as owner-opened with no acceptance, and a
  crash retry changes nothing."""
  eng = create_engine(f"sqlite:///{tmp_path / 'embed-lineage.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE chat_embed_grants (id INTEGER PRIMARY KEY, token_hash VARCHAR(64), "
      "browser_grant_id VARCHAR(64), browser_session_id VARCHAR(64))"
    ))
    conn.execute(text("INSERT INTO chat_embed_grants (id, token_hash) VALUES (1, 'old')"))
  migrations._add_embed_delegation_lineage(eng)
  migrations._add_embed_delegation_lineage(eng)
  columns = {c["name"] for c in inspect(eng).get_columns("chat_embed_grants")}
  assert {"delegation_id", "delegation_chat", "via_agent_chat", "consent_id"} <= columns
  with eng.connect() as conn:
    row = conn.execute(text(
      "SELECT delegation_id, delegation_chat, via_agent_chat, consent_id FROM chat_embed_grants"
    )).one()
  assert tuple(row) == (None, None, None, None)
  eng.dispose()

def test_sleep_meter_turn_end_index_upgrades_an_existing_runs_table(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'old-runs.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE chat_runs (id TEXT PRIMARY KEY, ended_at DATETIME)"))
  migrations._index_chat_run_end_time(eng)
  migrations._index_chat_run_end_time(eng)
  with eng.connect() as conn:
    plan = conn.execute(text(
      "EXPLAIN QUERY PLAN SELECT ended_at FROM chat_runs WHERE ended_at <= :end "
      "ORDER BY ended_at DESC LIMIT 1"
    ), {"end": "2026-12-10"}).one()
  assert "ix_chat_runs_ended_at" in plan[-1]


def test_credits_stable_installations_records_only_installations_present_at_upgrade(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'credits-stable.db'}")
  migrations._record_credits_stable_installations(eng)  # no apps table yet: nothing to do
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE apps (id INTEGER PRIMARY KEY, install_id VARCHAR(32))"))
    conn.execute(text("INSERT INTO apps (id, install_id) VALUES (1, 'a1'), (2, NULL), (3, 'c3')"))
  migrations._record_credits_stable_installations(eng)
  migrations._record_credits_stable_installations(eng)  # idempotent retry
  with eng.connect() as conn:
    rows = conn.execute(text(
      "SELECT install_id, app_id FROM credits_stable_installations ORDER BY app_id")).all()
  assert [tuple(row) for row in rows] == [("a1", 1), ("c3", 3)]


def test_retiring_standing_pull_grants_drops_both_tables_once(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'standing.db'}")
  migrations._retire_standing_pull_grants(eng)  # fresh database: nothing to drop
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE github_standing_pull_grants (id VARCHAR(36) PRIMARY KEY)"))
    conn.execute(text(
      "CREATE TABLE github_standing_pull_grant_uses (id VARCHAR(36) PRIMARY KEY, "
      "grant_id VARCHAR(36) REFERENCES github_standing_pull_grants(id))"
    ))
    conn.execute(text("INSERT INTO github_standing_pull_grants (id) VALUES ('g')"))
    conn.execute(text("INSERT INTO github_standing_pull_grant_uses (id, grant_id) VALUES ('u', 'g')"))
  migrations._retire_standing_pull_grants(eng)
  migrations._retire_standing_pull_grants(eng)
  from sqlalchemy import inspect as sa_inspect
  assert not {"github_standing_pull_grants", "github_standing_pull_grant_uses"} & set(
    sa_inspect(eng).get_table_names())
