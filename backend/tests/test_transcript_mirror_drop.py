"""Release 2 of per-message transcript storage: migration 0119 and its refusal.

Release 1 kept ``chats.messages`` as a mirror of the rows and marked each
converted chat in ``chat_transcript_state``. Release 2 removes the mirror and
everything around it, but only from a database whose every chat release 1 has
converted; otherwise it refuses before writing anything so release 1 can finish.
The models no longer map the column, so these tests build the database release 1
leaves (``_release_one_database``) from the schema migrations release 1 shipped.
"""

import json
import re
import sqlite3

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

import app.schema_migrations as migrations
from app import main, models, transcript_rows as rows
from app.chat_writer import create_chat
from app.schema_migrations import TRANSCRIPT_TRIGGERS, TranscriptConversionIncomplete

DROP = "0119_drop_transcript_mirror"

TYPED = [
  {"role": "user", "content": "héllo ☃ searchable", "ts": 1, "cid": "c-1"},
  {"role": "assistant", "id": "a-1", "content": "floats", "ts": 2,
   "blocks": [{"type": "text", "content": "x"}],
   # json.dumps writes NaN and Infinity, which only a JSON5 reading accepts.
   "values": [1.0, -0.0, 1e308, 0.1, float("nan"), float("inf"), float("-inf")]},
  {"role": "user", "content": "big", "ts": 3, "n": 2**63 + 1, "lone": "\ud800"},
  "a bare string item", 7, None,
  {"role": "assistant", "hidden": True, "content": "hidden reminder", "ts": 4},
]
# What release 1's conversion stores for a legacy value that was not a list.
DAMAGED = [{
  "role": "assistant",
  "content": "This chat's stored transcript is damaged. "
             "Its original bytes have been preserved for recovery.",
  "blocks": [{"type": "text",
              "content": "Damaged transcript — original preserved for recovery."}],
  "transcript_damage": True,
}]


def canonical(value):
  return json.dumps(value, sort_keys=True)


def _release_one_database(path, chats):
  """The database release 1 leaves: the legacy column holds each chat's rows as
  a JSON list, every chat is marked converted, and release 0's search index is
  still there. ``chats`` maps chat id to its transcript."""
  eng = create_engine(f"sqlite:///{path}")
  models.Base.metadata.create_all(eng)
  with eng.begin() as conn:
    conn.exec_driver_sql("ALTER TABLE chats ADD COLUMN messages JSON NOT NULL DEFAULT '[]'")
  migrations._create_chat_search_tables(eng)
  migrations._add_transcript_rows(eng)
  migrations._ensure_migration_ledger(eng)
  for version, _migration in migrations._SCHEMA_MIGRATIONS:
    if version != DROP:
      migrations._record_migration(eng, version)
  with Session(eng) as db:
    for chat_id, messages in chats.items():
      db.add(create_chat(id=chat_id, title=f"Title of {chat_id}", messages=messages))
    db.add(models.ChatTranscriptDamage(chat_id="damaged", raw=b"{broken", error="not JSON"))
    db.commit()
  with eng.begin() as conn:
    for (chat_id,) in conn.execute(text("SELECT id FROM chats")).all():
      bodies = [b for (b,) in conn.execute(text(
        "SELECT body FROM chat_messages WHERE chat_id = :id ORDER BY seq"), {"id": chat_id})]
      conn.execute(text("UPDATE chats SET messages = :m WHERE id = :id"),
                   {"m": "[" + ", ".join(bodies) + "]", "id": chat_id})
      # The update just deleted the marker; release 1's own mirror re-marks.
      conn.execute(text("INSERT OR IGNORE INTO chat_transcript_state (chat_id) VALUES (:id)"),
                   {"id": chat_id})
  return eng


def _schema(eng):
  with eng.connect() as conn:
    return {name: " ".join(sql.split()) for name, sql in conn.exec_driver_sql(
      "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL")}


def _triggers(eng):
  """The chat triggers: those of chats, their rows and their search entries."""
  with eng.connect() as conn:
    return {name for (name,) in conn.exec_driver_sql(
      "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'chat%'")}


def _boot(monkeypatch, eng):
  """The real database boot, against ``eng``."""
  monkeypatch.setattr(main, "engine", eng)
  return main._init_db()


# -- The migrated schema -------------------------------------------------------

def test_a_fresh_database_never_has_the_mirror_its_markers_or_the_old_search_index(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
  models.Base.metadata.create_all(eng)
  migrations.run_migrations(eng)

  schema = _schema(eng)
  assert "messages" not in {c["name"] for c in inspect(eng).get_columns("chats")}
  for gone in ("chat_transcript_state", "chat_search_docs", "chat_search_state",
               "chat_search_fts", "chats_messages_written", "chat_search_docs_ai",
               "chat_search_docs_ad", "ix_chat_search_docs_chat_message"):
    assert gone not in schema, gone
  assert not [name for name in schema if re.match(r"chat_search_(fts|docs|state)", name)]
  assert _triggers(eng) == set(TRANSCRIPT_TRIGGERS)
  assert "chat_transcript_state" not in schema["chats_deleted"]
  assert "chat_search_docs" not in schema["chats_deleted"]
  assert "chat_transcript_damage" in schema  # Damaged originals stay for recovery.
  assert DROP in {row["version"] for row in migrations.schema_migration_history(eng)}
  assert migrations.mapped_schema_gaps(eng) == []
  with Session(eng) as db:
    db.add(create_chat(id="born-after", title="Born after", messages=[{"role": "user", "content": "hi"}]))
    db.commit()
    assert rows.read_all(db, "born-after") == [{"role": "user", "content": "hi"}]


def test_the_suite_schema_is_the_migrated_schema(tmp_path):
  from app.database import engine
  fresh = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
  models.Base.metadata.create_all(fresh)
  migrations.run_migrations(fresh)
  keep = {"chat_messages", "chat_search_entries", "chat_transcript_damage", "chats_deleted",
          *TRANSCRIPT_TRIGGERS}
  by_suite, by_migration = _schema(engine), _schema(fresh)
  assert {k: v for k, v in by_suite.items() if k in keep} == {
    k: v for k, v in by_migration.items() if k in keep}
  assert "chat_transcript_state" not in by_suite and "messages" not in {
    c["name"] for c in inspect(engine).get_columns("chats")}


def test_the_migration_creates_the_same_transcript_tables_as_the_models(tmp_path):
  def tables(eng):
    with eng.connect() as conn:
      return sorted(re.sub(r"\s*([(),])\s*", r"\1", " ".join(sql.split())).replace("IF NOT EXISTS ", "")
                    for (sql,) in conn.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type IN ('table', 'index') AND tbl_name IN "
        "('chat_messages', 'chat_transcript_damage') AND sql IS NOT NULL"))
  by_models = create_engine(f"sqlite:///{tmp_path / 'models.db'}")
  models.Base.metadata.create_all(by_models)
  by_migration = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
  with by_migration.begin() as conn:
    conn.exec_driver_sql("CREATE TABLE chats (id VARCHAR(64) PRIMARY KEY, title TEXT)")
  migrations._add_transcript_rows(by_migration)
  assert tables(by_migration) == tables(by_models)


def test_boot_repair_installs_exactly_the_schema_the_migrations_leave(tmp_path):
  """The repair keeps its own copy of the DDL (the ledger hashes the migrations'
  code), so the two must be compared."""
  migrated = create_engine(f"sqlite:///{tmp_path / 'migrated.db'}")
  models.Base.metadata.create_all(migrated)
  migrations.run_migrations(migrated)
  repaired = create_engine(f"sqlite:///{tmp_path / 'repaired.db'}")
  models.Base.metadata.create_all(repaired)
  assert migrations.ensure_transcript_triggers(repaired) == list(TRANSCRIPT_TRIGGERS)
  owned = {"chat_search_entries", "chat_search_entries_fts", "ix_chat_search_entries_position",
           *TRANSCRIPT_TRIGGERS}
  strip = lambda sql: sql.replace("IF NOT EXISTS ", "")
  assert {k: strip(v) for k, v in _schema(repaired).items() if k in owned} == {
    k: strip(v) for k, v in _schema(migrated).items() if k in owned}


# -- Upgrading a release 1 database -------------------------------------------

def test_release_one_database_keeps_every_transcript_and_loses_only_the_mirror(tmp_path, monkeypatch):
  chats = {"typed": TYPED, "empty": [], "damaged": DAMAGED,
           **{f"bulk-{i}": [{"role": "user", "content": f"bulk question {i}", "ts": i},
                            {"role": "assistant", "id": f"a-{i}", "content": f"answer {i}", "ts": i + 1}]
              for i in range(12)}}
  eng = _release_one_database(tmp_path / "release1.db", chats)
  with eng.connect() as conn:
    before = {chat_id: json.loads(raw) for chat_id, raw in conn.execute(text("SELECT id, messages FROM chats"))}
    assert set(before) == set(chats) and "chats_messages_written" in _schema(eng)
  assert {k: canonical(v) for k, v in before.items()} == {k: canonical(v) for k, v in chats.items()}

  boot = _boot(monkeypatch, eng)

  assert boot.serviceable, boot
  schema = _schema(eng)
  assert "messages" not in {c["name"] for c in inspect(eng).get_columns("chats")}
  assert "chat_transcript_state" not in schema and "chats_messages_written" not in schema
  assert not [name for name in schema if re.match(r"chat_search_(fts|docs|state)", name)]
  assert _triggers(eng) == set(TRANSCRIPT_TRIGGERS)
  assert DROP in {row["version"] for row in migrations.schema_migration_history(eng)}
  with Session(eng) as db:
    for chat_id, transcript in before.items():
      assert canonical(rows.read_all(db, chat_id)) == canonical(transcript), chat_id
    assert db.get(models.Chat, "typed").has_messages is True
    assert db.get(models.Chat, "empty").has_messages is False
  with eng.connect() as conn:
    assert bytes(conn.execute(text(
      "SELECT raw FROM chat_transcript_damage WHERE chat_id = 'damaged'")).scalar()) == b"{broken"


def test_a_migrated_database_searches_deletes_and_creates_chats_without_the_mirror(tmp_path, monkeypatch):
  from app import chat_search
  eng = _release_one_database(tmp_path / "release1.db", {
    "typed": TYPED, "damaged": DAMAGED,
    "doomed": [{"role": "user", "content": "doomedword prose", "ts": 1}]})
  assert _boot(monkeypatch, eng).serviceable
  with Session(eng) as db:
    assert [hit["id"] for hit in chat_search.search(db, "searchable")] == ["typed"]
    assert [hit["id"] for hit in chat_search.search(db, "Title of typed")] == ["typed"]
    rows.append(db, "typed", {"role": "assistant", "content": "appended afterwards", "ts": 9})
    db.commit()
    assert [hit["id"] for hit in chat_search.search(db, "afterwards")] == ["typed"]
    db.get(models.Chat, "typed").title = "Renamed"
    db.commit()
    assert [hit["id"] for hit in chat_search.search(db, "Renamed")] == ["typed"]
    db.add(create_chat(id="newer", title="Newer", messages=[{"role": "user", "content": "newestword"}]))
    db.commit()
    assert [hit["id"] for hit in chat_search.search(db, "newestword")] == ["newer"]
    db.delete(db.get(models.Chat, "doomed"))
    db.delete(db.get(models.Chat, "damaged"))
    db.commit()
  with eng.connect() as conn:
    for table in ("chat_messages", "chat_search_entries", "chat_transcript_damage"):
      assert conn.execute(text(f"SELECT COUNT(*) FROM {table} WHERE chat_id IN ('doomed', 'damaged')")).scalar() == 0, table


def test_the_drop_is_all_or_nothing(tmp_path):
  eng = _release_one_database(tmp_path / "release1.db", {"typed": TYPED})
  with eng.begin() as conn:
    # A step after the first drops cannot run: the whole transaction must go.
    conn.exec_driver_sql("DROP TABLE chat_search_state")
    conn.exec_driver_sql("CREATE VIEW chat_search_state AS SELECT 1 AS chat_id")
  before = _schema(eng)

  with pytest.raises(Exception):
    migrations.run_migrations(eng)

  assert _schema(eng) == before
  with eng.connect() as conn:
    assert canonical(json.loads(conn.execute(text(
      "SELECT messages FROM chats WHERE id = 'typed'")).scalar())) == canonical(TYPED)
    assert conn.execute(text("SELECT COUNT(*) FROM chat_transcript_state")).scalar() == 1
  assert DROP not in {row["version"] for row in migrations.schema_migration_history(eng)}
  with eng.begin() as conn:
    conn.exec_driver_sql("DROP VIEW chat_search_state")
  migrations.run_migrations(eng)  # A retry once the cause is gone.
  assert "messages" not in {c["name"] for c in inspect(eng).get_columns("chats")}


def test_rerunning_the_drop_on_a_migrated_database_changes_nothing(tmp_path):
  eng = _release_one_database(tmp_path / "release1.db", {"typed": TYPED})
  migrations.run_migrations(eng)
  before = _schema(eng)
  migrations._drop_transcript_mirror(eng)
  assert _schema(eng) == before


# -- Refusal ------------------------------------------------------------------

def _snapshot(path):
  """Everything in the file a refused boot must leave alone."""
  with sqlite3.connect(path) as conn:
    return {"schema": conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall(),
            "chats": conn.execute("SELECT * FROM chats ORDER BY id").fetchall(),
            "rows": conn.execute("SELECT * FROM chat_messages ORDER BY chat_id, seq").fetchall(),
            "ledger": conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()}


def test_boot_refuses_before_any_write_while_a_chat_is_unconverted(tmp_path, monkeypatch, caplog):
  path = tmp_path / "release1.db"
  eng = _release_one_database(path, {"typed": TYPED, "other": [{"role": "user", "content": "kept"}]})
  with eng.begin() as conn:
    # The release before message rows wrote this chat: its update deletes the
    # marker, so the chat lives only in chats.messages again.
    conn.execute(text("UPDATE chats SET messages = :m WHERE id = 'typed'"),
                 {"m": json.dumps([*TYPED, {"role": "user", "content": "written by the older release"}])})
    # create_all would restore this table: a refused boot must not have run it.
    conn.exec_driver_sql("DROP TABLE location_positions")
  before = _snapshot(path)

  with caplog.at_level("CRITICAL"):
    boot = _boot(monkeypatch, eng)

  assert not boot.serviceable and boot.reason == "transcript_conversion_incomplete"
  assert "1 chat(s) are not converted" in caplog.text
  assert _snapshot(path) == before
  assert "location_positions" not in _schema(eng)


def test_the_refused_database_is_taken_once_release_one_has_converted_the_chat(tmp_path, monkeypatch):
  eng = _release_one_database(tmp_path / "release1.db", {"typed": TYPED})
  with eng.begin() as conn:
    conn.execute(text("UPDATE chats SET messages = :m WHERE id = 'typed'"),
                 {"m": json.dumps([{"role": "user", "content": "newer than the rows"}])})
  assert _boot(monkeypatch, eng).reason == "transcript_conversion_incomplete"

  with eng.begin() as conn:  # Release 1 converts: rows follow the legacy value, then the marker.
    conn.execute(text("DELETE FROM chat_messages WHERE chat_id = 'typed'"))
    conn.execute(text("INSERT INTO chat_messages (chat_id, seq, flags, body, role) "
                      "VALUES ('typed', 0, 33, :body, 'user')"),
                 {"body": json.dumps({"role": "user", "content": "newer than the rows"})})
    conn.execute(text("INSERT INTO chat_transcript_state (chat_id) VALUES ('typed')"))

  assert _boot(monkeypatch, eng).serviceable
  with Session(eng) as db:
    assert rows.read_all(db, "typed") == [{"role": "user", "content": "newer than the rows"}]


def test_a_database_that_never_ran_release_one_is_refused_when_it_has_chats(tmp_path):
  """No marker table at all: every chat is unconverted."""
  eng = create_engine(f"sqlite:///{tmp_path / 'release0.db'}")
  with eng.begin() as conn:
    conn.exec_driver_sql("CREATE TABLE chats (id VARCHAR(64) PRIMARY KEY, messages JSON NOT NULL)")
    conn.exec_driver_sql("INSERT INTO chats VALUES ('only-in-the-column', '[1]')")
  with eng.connect() as conn:
    with pytest.raises(TranscriptConversionIncomplete, match="1 chat"):
      migrations.require_converted_transcripts(conn)
  with eng.begin() as conn:
    conn.exec_driver_sql("DELETE FROM chats")
  with eng.connect() as conn:
    migrations.require_converted_transcripts(conn)  # No chat, nothing to lose.


def test_a_failed_conversion_holds_the_drop_back(tmp_path, monkeypatch):
  """A chat release 1 could not convert has no marker, so it blocks the drop
  until someone fixes it; every converted chat stays readable meanwhile."""
  eng = _release_one_database(tmp_path / "release1.db", {"fine": TYPED, "stuck": TYPED})
  with eng.begin() as conn:
    conn.execute(text("DELETE FROM chat_transcript_state WHERE chat_id = 'stuck'"))
  boot = _boot(monkeypatch, eng)
  assert boot.reason == "transcript_conversion_incomplete"
  with eng.connect() as conn:
    assert "messages" in {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(chats)")}


def test_a_soft_deleted_unconverted_chat_still_holds_the_drop_back(tmp_path):
  """A tombstoned chat is kept until purge, and its legacy value is its only
  copy of whatever the release before wrote, so it counts."""
  eng = _release_one_database(tmp_path / "release1.db", {"typed": TYPED, "other": TYPED})
  with eng.begin() as conn:
    conn.execute(text("UPDATE chats SET messages = :m, deleted_at = CURRENT_TIMESTAMP WHERE id = 'typed'"),
                 {"m": json.dumps([{"role": "user", "content": "written, then deleted"}])})
  with eng.connect() as conn:
    assert conn.execute(text("SELECT COUNT(*) FROM chat_transcript_state WHERE chat_id = 'typed'")).scalar() == 0
    with pytest.raises(TranscriptConversionIncomplete, match="1 chat"):
      migrations.require_converted_transcripts(conn)


def test_a_marked_chat_whose_rows_were_lost_holds_the_drop_back(tmp_path, monkeypatch):
  path = tmp_path / "release1.db"
  eng = _release_one_database(path, {"typed": TYPED, "other": [{"role": "user", "content": "kept"}]})
  with eng.begin() as conn:
    conn.execute(text("DELETE FROM chat_messages WHERE chat_id = 'typed'"))  # The marker stays.
  before = _snapshot(path)

  with pytest.raises(TranscriptConversionIncomplete, match="1 chat") as refused:
    migrations.run_migrations(eng)

  assert migrations._CHECKPOINT_RELEASE in str(refused.value)
  assert _snapshot(path) == before
  assert DROP not in {row["version"] for row in migrations.schema_migration_history(eng)}
  assert _boot(monkeypatch, eng).reason == "transcript_conversion_incomplete"
  assert _snapshot(path) == before


@pytest.mark.parametrize("legacy", ["{broken", "{}", "null", "[1, 2]"])
def test_a_marked_chat_whose_copies_disagree_in_any_way_holds_the_drop_back(tmp_path, legacy):
  """Not valid JSON, not an array, or a different length: the release will not
  choose between the copies, and a malformed value is a refusal, not a crash."""
  path = tmp_path / "release1.db"
  eng = _release_one_database(path, {"typed": TYPED})
  with eng.begin() as conn:
    conn.execute(text("UPDATE chats SET messages = :m WHERE id = 'typed'"), {"m": legacy})
    conn.execute(text("INSERT OR IGNORE INTO chat_transcript_state (chat_id) VALUES ('typed')"))
  before = _snapshot(path)

  with pytest.raises(TranscriptConversionIncomplete, match="1 chat"):
    migrations.run_migrations(eng)

  assert _snapshot(path) == before


def test_the_copies_of_every_chat_are_counted_not_only_the_first(tmp_path):
  eng = _release_one_database(tmp_path / "release1.db", {f"c{i}": TYPED for i in range(5)})
  with eng.begin() as conn:
    conn.execute(text("DELETE FROM chat_messages WHERE chat_id IN ('c1', 'c3', 'c4')"))
  with pytest.raises(TranscriptConversionIncomplete, match="3 chat"):
    migrations.run_migrations(eng)


def test_a_failed_drop_for_lack_of_disk_rolls_back_and_says_how_much_to_free(tmp_path, caplog):
  from sqlalchemy import event
  from sqlalchemy.exc import OperationalError
  path = tmp_path / "release1.db"
  eng = _release_one_database(path, {"typed": TYPED})
  before = _snapshot(path)

  @event.listens_for(eng, "before_cursor_execute")
  def disk_fills_up(_conn, _cursor, statement, *_rest):
    if statement.startswith("ALTER TABLE chats DROP COLUMN"):
      raise OperationalError(statement, {}, Exception("database or disk is full"))

  with caplog.at_level("CRITICAL"):
    with pytest.raises(OperationalError):
      migrations.run_migrations(eng)

  assert "free at least that much on the data volume" in caplog.text
  assert _snapshot(path) == before
  event.remove(eng, "before_cursor_execute", disk_fills_up)
  migrations.run_migrations(eng)  # Once there is room.
  assert "messages" not in {c["name"] for c in inspect(eng).get_columns("chats")}


def test_a_failure_that_is_not_about_disk_logs_no_disk_hint(tmp_path, caplog):
  from sqlalchemy import event
  eng = _release_one_database(tmp_path / "release1.db", {"typed": TYPED})

  @event.listens_for(eng, "before_cursor_execute")
  def broken(_conn, _cursor, statement, *_rest):
    if statement.startswith("ALTER TABLE chats DROP COLUMN"):
      raise RuntimeError("something else broke")

  with caplog.at_level("CRITICAL"):
    with pytest.raises(RuntimeError):
      migrations.run_migrations(eng)
  assert "free at least" not in caplog.text


def test_every_refusal_names_the_checkpoint_release_and_so_do_the_docs(tmp_path):
  """One release is named wherever an owner is told what to run."""
  from pathlib import Path
  sha = migrations._CHECKPOINT_RELEASE
  assert re.fullmatch(r"[0-9a-f]{40}", sha)
  root = Path(__file__).resolve().parents[2]
  for relative in ("COMPATIBILITY.md", "TRANSCRIPT_STORAGE_DESIGN.md", "scripts/deploy-prod.sh",
                   "backend/scripts/seed-skills/platform-maintenance.md"):
    assert sha in (root / relative).read_text(encoding="utf-8"), relative
  eng = create_engine(f"sqlite:///{tmp_path / 'release0.db'}")
  with eng.begin() as conn:
    conn.exec_driver_sql("CREATE TABLE chats (id VARCHAR(64) PRIMARY KEY, messages JSON NOT NULL)")
    conn.exec_driver_sql("INSERT INTO chats VALUES ('only-in-the-column', '[1]')")
  with eng.connect() as conn:
    with pytest.raises(TranscriptConversionIncomplete) as unconverted:
      migrations.require_converted_transcripts(conn)
  assert sha in str(unconverted.value)


def test_a_missing_detection_trigger_holds_the_drop_back(tmp_path, monkeypatch, caplog):
  """Without chats_messages_written a write by the release before could have
  gone unnoticed, so a marker proves nothing; release 1's boot repairs it."""
  path = tmp_path / "release1.db"
  eng = _release_one_database(path, {"typed": TYPED})
  with eng.begin() as conn:
    conn.exec_driver_sql("DROP TRIGGER chats_messages_written")
  before = _snapshot(path)

  with caplog.at_level("CRITICAL"):
    boot = _boot(monkeypatch, eng)

  assert boot.reason == "transcript_conversion_incomplete"
  assert "trigger that notices the previous release writing a chat is missing" in caplog.text
  assert migrations._CHECKPOINT_RELEASE in caplog.text
  assert _snapshot(path) == before


def test_a_database_without_chats_needs_no_detection_trigger(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
  with eng.begin() as conn:
    conn.exec_driver_sql("CREATE TABLE chats (id VARCHAR(64) PRIMARY KEY, messages JSON NOT NULL)")
  with eng.connect() as conn:
    migrations.require_converted_transcripts(conn)


def test_readiness_names_the_refusal(client, monkeypatch):
  from app.startup import DatabaseBootResult
  monkeypatch.setattr(main, "_DATABASE_BOOT_RESULT",
                      DatabaseBootResult(failure_reason="transcript_conversion_incomplete"))
  response = client.get("/api/ready")
  assert response.status_code == 503
  assert response.json()["reason"] == "transcript_conversion_incomplete"


# -- Boot repair ---------------------------------------------------------------

def test_boot_reinstalls_a_lost_trigger_and_later_writes_are_indexed_again(tmp_path):
  from app import chat_search
  eng = create_engine(f"sqlite:///{tmp_path / 'repair.db'}")
  models.Base.metadata.create_all(eng)
  migrations.run_migrations(eng)
  with eng.begin() as conn:
    conn.exec_driver_sql("DROP TRIGGER chat_messages_ai")
  assert migrations.ensure_transcript_triggers(eng) == ["chat_messages_ai"]
  assert migrations.ensure_transcript_triggers(eng) == []
  with Session(eng) as db:
    db.add(create_chat(id="after-repair", title="After", messages=[{"role": "user", "content": "indexedword"}]))
    db.commit()
    assert [hit["id"] for hit in chat_search.search(db, "indexedword")] == ["after-repair"]


def test_trigger_repair_removes_what_deleted_chats_left_and_refreshes_titles(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'repair.db'}")
  models.Base.metadata.create_all(eng)
  migrations.run_migrations(eng)
  with Session(eng) as db:
    db.add(create_chat(id="kept", title="Old", messages=[{"role": "user", "content": "kept prose"}]))
    db.add(create_chat(id="gone", title="Gone", messages=[{"role": "user", "content": "gone prose"}]))
    db.add(models.ChatTranscriptDamage(chat_id="gone", raw=b"x", error="e"))
    db.commit()
  with eng.begin() as conn:
    conn.exec_driver_sql("DROP TRIGGER chats_deleted")
    conn.exec_driver_sql("DROP TRIGGER chats_title_au")
    conn.exec_driver_sql("DELETE FROM chats WHERE id = 'gone'")
    conn.exec_driver_sql("UPDATE chats SET title = 'New' WHERE id = 'kept'")

  assert sorted(migrations.ensure_transcript_triggers(eng)) == ["chats_deleted", "chats_title_au"]

  with eng.connect() as conn:
    for table in ("chat_messages", "chat_search_entries", "chat_transcript_damage"):
      assert conn.execute(text(f"SELECT COUNT(*) FROM {table} WHERE chat_id = 'gone'")).scalar() == 0, table
    assert conn.execute(text(
      "SELECT text FROM chat_search_entries WHERE chat_id = 'kept' AND seq = -1")).scalar() == "New"
    assert conn.execute(text("SELECT COUNT(*) FROM chat_messages WHERE chat_id = 'kept'")).scalar() == 1


def test_search_no_longer_reports_chats_awaiting_conversion(client, auth):
  response = client.get("/api/chats/search?q=anything", headers=auth)
  assert response.status_code == 200
  assert "X-Search-Unindexed-Chats" not in response.headers
