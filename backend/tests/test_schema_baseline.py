"""A new database has the schema an upgraded one has, by meaning.

``create_all`` plus ``schema_baseline`` builds new databases; the frozen
fixture is a real new database of the upgrade floor release, v0.0.4. Both must
end up with the same tables, columns, types, defaults, keys, indexes, triggers
and FTS tables, apart from what old migrations left behind that nothing maps.
"""

import re
import sqlite3
from pathlib import Path

from sqlalchemy import create_engine

from app import models
from app.schema_baseline import create_baseline_schema
from app.schema_migrations import mapped_schema_gaps, run_migrations

FLOOR_SCHEMA = Path(__file__).parent / "fixtures" / "schema_v0_0_4.sql"

# Unmapped leftovers of migrations at or below the floor. Upgraded databases
# keep them (nothing is dropped); new ones never get them, since no current
# code, no v0.0.4 code and no built-in fallback copy reads them.
LEFTOVERS = {
  "apps.icon_ownership_split",
  "chat_embed_grants.browser_grant_epoch",
  "chat_runs.browser_grant_epoch",
  "chat_runs.delivered_message_count",
  "chat_runs.delivered_prefix_hash",
  "chat_runs.goal_plan_json",
  "chat_runs.goal_plan_revision",
  "chat_runs.goal_plan_revision_at_admission",
  "chat_runs.progress_expires_at",
  "delegations.browser_grant_epoch",
  "delegations.parent_woken_at",
  "delegations.result_incorporated_at",
  "received_project_invites.live_copy",
  "chat_continuity",
  "chat_continuity_entries",
  "goal_identity_0086_snapshot",
  # Duplicates the model's UNIQUE constraint on the same three columns.
  "agent_coordination_messages.index:uq_agent_coordination_run_send_target",
}


def _schema(path: Path) -> dict[str, object]:
  """Every schema object, keyed ``table``, ``table.column`` or
  ``table.index:name``; column order is not part of a column's meaning."""
  connection = sqlite3.connect(path)
  try:
    found: dict[str, object] = {}
    for kind, name, table, sql in connection.execute(
      "SELECT type, name, tbl_name, sql FROM sqlite_master"
    ):
      sql = re.sub(r"\s+", " ", (sql or "").replace('"', "")).strip()
      if kind == "trigger":
        found[f"trigger:{name}"] = sql
      elif kind == "table" and name != "schema_migrations":
        if sql.startswith("CREATE VIRTUAL"):
          found[name] = sql
          continue
        found[name] = (
          sorted(row[2:] for row in connection.execute(f"PRAGMA foreign_key_list('{name}')")),
          sorted(re.findall(r"CHECK ?\((?:[^()]|\([^()]*\))*\)", sql)),
        )
        for _cid, column, kind_, notnull, default, pk in connection.execute(
          f"PRAGMA table_info('{name}')"
        ):
          found[f"{name}.{column}"] = (kind_.upper(), notnull, default, pk)
        for _seq, index, unique, origin, partial in connection.execute(
          f"PRAGMA index_list('{name}')"
        ):
          columns = [row[2] for row in connection.execute(f"PRAGMA index_info('{index}')")]
          index_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = ?", (index,)
          ).fetchone()
          where = (index_sql and index_sql[0] or "").partition(" WHERE ")[2]
          key = index if origin == "c" else f"{origin}:{','.join(columns)}"
          found[f"{name}.index:{key}"] = (unique, columns, re.sub(r"\s+", " ", where))
    return found
  finally:
    connection.close()


def _differences(new: dict, upgraded: dict) -> dict[str, tuple]:
  return {
    key: (new.get(key), upgraded.get(key))
    for key in new.keys() | upgraded.keys()
    if new.get(key) != upgraded.get(key)
  }


def _leftover(key: str) -> bool:
  return key in LEFTOVERS or key.split(".")[0] in LEFTOVERS


def _new_database(path: Path) -> Path:
  engine = create_engine(f"sqlite:///{path}")
  models.Base.metadata.create_all(bind=engine)
  create_baseline_schema(engine)
  engine.dispose()
  return path


def _upgraded_floor_database(path: Path) -> Path:
  with sqlite3.connect(path) as connection:
    connection.executescript(FLOOR_SCHEMA.read_text(encoding="utf-8"))
  engine = create_engine(f"sqlite:///{path}")
  # Boot order: new tables first, then the migrations above the floor.
  models.Base.metadata.create_all(bind=engine)
  run_migrations(engine)
  assert mapped_schema_gaps(engine) == []
  engine.dispose()
  return path


def test_a_new_database_matches_a_v0_0_4_database_this_version_upgraded(tmp_path, monkeypatch):
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  new = _schema(_new_database(tmp_path / "new.db"))
  upgraded = _schema(_upgraded_floor_database(tmp_path / "floor.db"))

  assert {key for key in _differences(new, upgraded) if not _leftover(key)} == set()
  # Each listed leftover is really kept by an upgrade and left out of a new database.
  assert LEFTOVERS <= upgraded.keys()
  assert not LEFTOVERS & new.keys()


def test_the_baseline_equals_what_the_floor_migrations_built(tmp_path, monkeypatch):
  """Until they are deleted, running every migration on a new database is the
  reference the baseline replaces."""
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  migrated = tmp_path / "migrated.db"
  engine = create_engine(f"sqlite:///{migrated}")
  models.Base.metadata.create_all(bind=engine)
  run_migrations(engine)
  engine.dispose()

  differences = _differences(_schema(_new_database(tmp_path / "new.db")), _schema(migrated))
  assert {key for key in differences if not _leftover(key)} == set()


def test_the_baseline_can_run_again_after_an_interruption(tmp_path):
  path = _new_database(tmp_path / "new.db")
  first = _schema(path)
  engine = create_engine(f"sqlite:///{path}")
  create_baseline_schema(engine)
  engine.dispose()
  assert _schema(path) == first
