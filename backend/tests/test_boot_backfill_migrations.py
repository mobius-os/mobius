"""Upgrade-only boot backfills run once from the ledger, not on every restart.

Comparing ``chats.provider``/``session_id`` in SQLite walks each row's inline
transcript first, so the per-boot session-link scan read the whole transcript
mirror from disk on every restart. Historical session-link seeding is now
ledger migration 0120. The prompt-snapshot sweep stays per boot (it composes
live prompts) but reads only the partial index from migration 0121 instead of
every chat row.
"""
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

import app.schema_migrations as migrations
import app.startup as startup
from app import models
from app.schema_migrations import run_migrations, schema_migration_history
from tests.test_db_migrations import _without_the_mirror_drop


PREVIOUS_RELEASE_SCHEMA = Path(__file__).parent / "fixtures" / "schema_0013.sql"
SEED = "0120_seed_historical_session_links"
PROMPT_INDEX = "0121_chat_unsnapshotted_prompt_index"


def _versions_before(target: str) -> tuple:
  versions = [version for version, _migration in migrations._SCHEMA_MIGRATIONS]
  return migrations._SCHEMA_MIGRATIONS[:versions.index(target)]


def _insert_chat(eng, chat_id, **values):
  """A chats row as the release on disk writes it, whatever its columns."""
  row = {"id": chat_id, **values}
  with eng.begin() as conn:
    for _cid, name, kind, notnull, default, pk in conn.execute(text("PRAGMA table_info(chats)")):
      if notnull and default is None and not pk and name not in row:
        if kind.upper() in ("BOOLEAN", "INTEGER"):
          row[name] = 0
        elif kind.upper() == "JSON":
          row[name] = "[]"
        elif kind.upper() in ("DATETIME", "TIMESTAMP"):
          row[name] = datetime(2026, 1, 1)
        else:
          row[name] = ""
    conn.execute(text(
      f"INSERT INTO chats ({', '.join(row)}) VALUES ({', '.join(':' + n for n in row)})"
    ), row)


def _links(eng) -> dict:
  with eng.connect() as conn:
    return {
      (provider, session_id): chat_id
      for provider, session_id, chat_id in conn.execute(text(
        "SELECT provider, session_id, chat_id FROM chat_session_links"
      ))
    }


def _release_before_seed(tmp_path, monkeypatch, start):
  """A database exactly as the release before 0120 left it, with its chats."""
  db_path = tmp_path / "upgrade.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(bind=eng)
  monkeypatch.setattr(migrations, "_SCHEMA_MIGRATIONS", _versions_before(SEED))
  run_migrations(eng)
  monkeypatch.undo()
  _insert_chat(eng, "chat-claude", provider="claude", session_id="sess-A")
  _insert_chat(eng, "chat-codex", provider="codex", session_id="sess-B")
  _insert_chat(eng, "chat-empty", provider="claude", session_id="")
  _insert_chat(eng, "chat-none", provider="claude", session_id=None)
  _insert_chat(eng, "chat-existing", provider="claude", session_id="sess-linked")
  _insert_chat(eng, "chat-claimant", provider="claude", session_id="sess-linked")
  _insert_chat(eng, "chat-ambiguous-1", provider="codex", session_id="sess-shared")
  _insert_chat(eng, "chat-ambiguous-2", provider="codex", session_id="sess-shared")
  with eng.begin() as conn:
    conn.execute(text(
      "INSERT INTO chat_session_links (provider, session_id, chat_id) "
      "VALUES ('claude', 'sess-linked', 'chat-existing')"
    ))
  return eng


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_first_boot_after_upgrade_seeds_historical_session_links_once(
  tmp_path, monkeypatch, start,
):
  eng = _release_before_seed(tmp_path, monkeypatch, start)
  # The chats above sit only in the old transcript column, which is how that
  # release wrote them; this test is about the seeding, not the mirror drop.
  _without_the_mirror_drop(monkeypatch)
  try:
    run_migrations(eng)

    assert SEED in {row["version"] for row in schema_migration_history(eng)}
    assert migrations.mapped_schema_gaps(eng) == []
    # Existing links win; a pair several chats claim stays unlinked.
    assert _links(eng) == {
      ("claude", "sess-A"): "chat-claude",
      ("codex", "sess-B"): "chat-codex",
      ("claude", "sess-linked"): "chat-existing",
    }
    with Session(eng) as db:
      seeded = db.get(models.ChatSessionLink, ("claude", "sess-A"))
      assert seeded.first_seen_at == seeded.last_seen_at
      assert seeded.resume_retired_at is None

    migrations._seed_historical_session_links(eng)  # A crash retry adds nothing.
    assert len(_links(eng)) == 3
  finally:
    eng.dispose()


def test_recorded_session_link_seeding_is_skipped_on_later_boots(tmp_path, monkeypatch):
  eng = _release_before_seed(tmp_path, monkeypatch, "fresh")
  try:
    run_migrations(eng)
    history = schema_migration_history(eng)
    _insert_chat(eng, "chat-later", provider="claude", session_id="sess-later")

    run_migrations(eng)  # The next restart.

    assert schema_migration_history(eng) == history
    assert ("claude", "sess-later") not in _links(eng)
  finally:
    eng.dispose()


def test_interrupted_session_link_seeding_reruns_on_the_next_boot(tmp_path, monkeypatch):
  eng = _release_before_seed(tmp_path, monkeypatch, "fresh")

  def interrupted(_eng):
    raise RuntimeError("process stopped mid-seed")

  try:
    monkeypatch.setattr(migrations, "_SCHEMA_MIGRATIONS", tuple(
      (version, interrupted if version == SEED else migration)
      for version, migration in migrations._SCHEMA_MIGRATIONS
    ))
    with pytest.raises(RuntimeError, match="mid-seed"):
      run_migrations(eng)
    monkeypatch.undo()
    assert SEED not in {row["version"] for row in schema_migration_history(eng)}
    assert ("claude", "sess-A") not in _links(eng)

    run_migrations(eng)

    assert SEED in {row["version"] for row in schema_migration_history(eng)}
    assert _links(eng)[("claude", "sess-A")] == "chat-claude"
  finally:
    eng.dispose()


def test_boot_plan_no_longer_rescans_every_chat_for_session_links():
  names = {task.name for task in startup.DATABASE_STARTUP_TASKS}
  assert "backfill session links" not in names
  assert "backfill prompt snapshots" in names


def _prompt_backfill_plan(eng) -> str:
  with Session(eng) as db:
    query = (
      db.query(models.Chat)
      .filter(models.Chat.system_prompt_snapshot_id.is_(None))
      .order_by(models.Chat.created_at.asc(), models.Chat.id.asc())
    )
    sql = str(query.statement.compile(eng, compile_kwargs={"literal_binds": True}))
  with eng.connect() as conn:
    return " ".join(row[-1] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql))


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_prompt_snapshot_sweep_reads_the_unsnapshotted_index_not_every_chat(
  tmp_path, monkeypatch, start,
):
  db_path = tmp_path / "prompt-index.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
    eng = create_engine(f"sqlite:///{db_path}")
    monkeypatch.setattr(migrations, "_SCHEMA_MIGRATIONS", _versions_before(PROMPT_INDEX))
    models.Base.metadata.create_all(bind=eng)
    run_migrations(eng)
    monkeypatch.undo()
    assert "ix_chats_prompt_unsnapshotted" not in _prompt_backfill_plan(eng)
  else:
    eng = create_engine(f"sqlite:///{db_path}")
  try:
    models.Base.metadata.create_all(bind=eng)
    run_migrations(eng)
    migrations._add_chat_unsnapshotted_prompt_index(eng)  # Idempotent retry.

    plan = _prompt_backfill_plan(eng)
    assert "ix_chats_prompt_unsnapshotted" in plan
    assert "TEMP B-TREE" not in plan
    assert PROMPT_INDEX in {row["version"] for row in schema_migration_history(eng)}
    assert migrations.mapped_schema_gaps(eng) == []
  finally:
    eng.dispose()
