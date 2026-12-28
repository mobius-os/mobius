"""Migration 0123 retires ``chats.messages`` without losing a transcript byte.

Each test builds the database the previous release leaves behind (0087's row
storage with its legacy mirror, ledgered up to 0114), writes it with raw SQL
exactly as that release does (converted chats with a byte-exact mirror,
chats it wrote last without a conversion marker, damaged and JSON-null
values, branched and multi-megabyte chats), then upgrades it through the real
migration runner.
"""

import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

import app.schema_migrations as migrations
from app.schema_baseline import TRANSCRIPT_TRIGGERS
from app import chat_search, models, transcript_rows as rows
from app.schema_migrations import mapped_schema_gaps, run_migrations

PREVIOUS_RELEASE_SCHEMA = Path(__file__).parent / "fixtures" / "schema_0013.sql"
RETIREMENT = "0123_retire_transcript_mirror"
PLACEHOLDER = [{
  "role": "assistant",
  "content": "This chat's stored transcript is damaged. "
             "Its original bytes have been preserved for recovery.",
  "blocks": [{"type": "text",
              "content": "Damaged transcript — original preserved for recovery."}],
  "transcript_damage": True,
}]
TYPED = [
  {"role": "user", "content": "héllo ☃ typed prose", "ts": 1, "cid": "c-1"},
  {"role": "assistant", "id": "a-1", "content": "floats", "ts": 2.0,
   "blocks": [{"type": "text", "content": "x"}],
   "values": [1.0, -0.0, 1e308, 0.1, float("nan"), float("inf"), float("-inf")]},
  {"role": "user", "content": "big", "ts": 3, "n": 2**63 + 1, "lone": "\ud800"},
  "a bare string item", 7, None,
  {"role": "assistant", "hidden": True, "content": "hidden reminder", "ts": 4},
  {"role": "user", "ts": 5, "attachments": [{"name": "kept.txt"}]},
]


def canonical(value):
  return json.dumps(value, sort_keys=True)


def mirror_of(messages) -> str:
  """The previous release's serializer: default ``json.dumps`` of the list."""
  return json.dumps(messages)


def previous_release_database(tmp_path, monkeypatch, start):
  """A database as the previous release leaves it: ledgered up to 0114."""
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  db_path = tmp_path / "previous.db"
  if start == "schema_0013":
    with sqlite3.connect(db_path) as connection:
      connection.executescript(PREVIOUS_RELEASE_SCHEMA.read_text(encoding="utf-8"))
  eng = create_engine(f"sqlite:///{db_path}")
  models.Base.metadata.create_all(bind=eng)
  if start == "fresh":
    with eng.begin() as conn:  # That release's own chats table had the column.
      conn.execute(text("ALTER TABLE chats ADD COLUMN messages JSON NOT NULL DEFAULT '[]'"))
  versions = [version for version, _migration in migrations._SCHEMA_MIGRATIONS]
  previous = versions.index(RETIREMENT)
  with monkeypatch.context() as patch:
    patch.setattr(migrations, "_SCHEMA_MIGRATIONS", migrations._SCHEMA_MIGRATIONS[:previous])
    run_migrations(eng)
  return eng


def insert_chat(eng, chat_id, legacy: bytes | str, **values):
  row = {"id": chat_id, "title": values.pop("title", chat_id), **values}
  with eng.begin() as conn:
    for _cid, name, kind, notnull, default, pk in conn.execute(text("PRAGMA table_info(chats)")):
      if notnull and default is None and not pk and name not in row:
        row[name] = 0 if kind.upper() in ("BOOLEAN", "INTEGER") else (
          "[]" if kind.upper() == "JSON" else "")
    row["messages"] = legacy
    conn.execute(text(
      f"INSERT INTO chats ({', '.join(row)}) VALUES ({', '.join(':' + n for n in row)})"
    ), row)


def write_rows(eng, chat_id, messages):
  with eng.begin() as conn:
    conn.execute(text("DELETE FROM chat_messages WHERE chat_id = :id"), {"id": chat_id})
    for seq, body in enumerate(messages):
      projection = rows.attributes(body)
      encode = lambda value: None if value is None else json.dumps(value)
      conn.execute(text(
        "INSERT INTO chat_messages (chat_id, seq, message_key, message_id, client_id, role, ts, "
        "flags, body) VALUES (:chat_id, :seq, :message_key, :message_id, :client_id, :role, :ts, "
        ":flags, :body)"
      ), {"chat_id": chat_id, "seq": seq, "message_key": projection["message_key"],
          "message_id": encode(projection["message_id"]), "client_id": encode(projection["client_id"]),
          "role": projection["role"], "ts": encode(projection["ts"]), "flags": projection["flags"],
          "body": json.dumps(body)})


def mark_converted(eng, chat_id):
  with eng.begin() as conn:
    conn.execute(text("INSERT INTO chat_transcript_state (chat_id) VALUES (:id)"), {"id": chat_id})


def converted_chat(eng, chat_id, messages, **values):
  """A chat the previous release converted: rows, marker, exact mirror."""
  insert_chat(eng, chat_id, mirror_of(messages), has_messages=bool(messages), **values)
  write_rows(eng, chat_id, messages)
  mark_converted(eng, chat_id)


def big_transcript(size_bytes, tag):
  filler = "y" * 2000
  return [{"role": "user" if i % 2 == 0 else "assistant", "id": f"{tag}-{i}", "ts": i,
           "content": f"{tag} {i} {filler}"} for i in range(size_bytes // 2100)]


def seed_every_kind(eng):
  """Every state the previous release can leave a chat in; returns the
  transcript each must read as afterwards."""
  expected = {}
  converted_chat(eng, "converted", TYPED)
  expected["converted"] = TYPED
  # Branching copies the source transcript into a new converted chat.
  branched = TYPED[:2] + [{"role": "user", "content": "branched follow-up", "ts": 9}]
  converted_chat(eng, "branched", branched,
                 branch_origin=json.dumps({"chat_id": "converted", "message_index": 1}))
  expected["branched"] = branched
  for n in range(3):
    big = big_transcript(3_000_000, f"big{n}")
    if n == 0:
      converted_chat(eng, f"big-{n}", big)
    else:  # Written last by the release before rows: no marker, legacy only.
      insert_chat(eng, f"big-{n}", mirror_of(big))
    expected[f"big-{n}"] = big
  # The previous release's own whitespace and float spelling: same JSON.
  spaced = '[{"role":"user","content":"spaced straggler prose",  "ts":1.0}, 5]'
  insert_chat(eng, "unconverted", spaced)
  expected["unconverted"] = json.loads(spaced)
  # Converted once, then written again by the release before rows: its
  # marker is gone and its rows are stale.
  stale = [{"role": "user", "content": "old"}]
  newer = stale + [{"role": "assistant", "content": "written after conversion"}]
  insert_chat(eng, "reconvert", mirror_of(newer))
  write_rows(eng, "reconvert", stale)
  expected["reconvert"] = newer
  insert_chat(eng, "damaged", b"{not json")
  expected["damaged"] = PLACEHOLDER
  insert_chat(eng, "not-a-list", b'{"a": 1}')
  expected["not-a-list"] = PLACEHOLDER
  insert_chat(eng, "json-null", "null")
  expected["json-null"] = []
  insert_chat(eng, "empty", "[]")
  expected["empty"] = []
  # A converted chat whose mirror the rows do not reproduce (never produced
  # by either release; the migration must still keep those bytes).
  converted_chat(eng, "drifted", [{"role": "user", "content": "row truth"}])
  with eng.begin() as conn:
    conn.execute(text("DROP TRIGGER chats_messages_written"))
    conn.execute(text("UPDATE chats SET messages = :m WHERE id = 'drifted'"),
                 {"m": mirror_of([{"role": "user", "content": "mirror only"}])})
    conn.execute(text(
      "CREATE TRIGGER chats_messages_written AFTER UPDATE OF messages ON chats "
      "BEGIN DELETE FROM chat_transcript_state WHERE chat_id = NEW.id; END"))
  expected["drifted"] = [{"role": "user", "content": "row truth"}]
  return expected


def legacy_values(eng) -> dict[str, bytes]:
  with eng.connect() as conn:
    return {chat_id: bytes(raw) for chat_id, raw in conn.execute(text(
      "SELECT id, CAST(messages AS BLOB) FROM chats"))}


def damage(eng) -> dict[str, list[bytes]]:
  kept: dict[str, list[bytes]] = {}
  with eng.connect() as conn:
    for chat_id, raw in conn.execute(text(
        "SELECT chat_id, raw FROM chat_transcript_damage ORDER BY id")):
      kept.setdefault(chat_id, []).append(bytes(raw))
  return kept


def schema_names(eng, kind):
  with eng.connect() as conn:
    return {name for (name,) in conn.execute(
      text("SELECT name FROM sqlite_master WHERE type = :kind"), {"kind": kind})}


def chat_columns(eng):
  with eng.connect() as conn:
    return {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(chats)")}


def assert_previous_release_state_intact(eng, before: dict[str, bytes]):
  """What a rollback to the previous release would still read exactly."""
  assert "messages" in chat_columns(eng)
  assert legacy_values(eng) == before
  assert {"chats_messages_written", "chats_deleted"} <= schema_names(eng, "trigger")
  assert "chat_transcript_state" in schema_names(eng, "table")


def assert_retired_exactly(eng, expected, legacy_before):
  assert "messages" not in chat_columns(eng)
  assert mapped_schema_gaps(eng) == []
  tables, triggers = schema_names(eng, "table"), schema_names(eng, "trigger")
  assert not {"chat_transcript_state", "chat_search_docs", "chat_search_state",
              "chat_search_fts"} & tables
  assert "chats_messages_written" not in triggers
  assert set(TRANSCRIPT_TRIGGERS) <= triggers
  with Session(eng) as db:
    for chat_id, messages in expected.items():
      assert canonical(rows.read_all(db, chat_id)) == canonical(messages), chat_id
      assert db.get(models.Chat, chat_id).has_messages is bool(messages), chat_id
  kept = damage(eng)
  # Bytes the rows do not reproduce survive exactly; nothing else is copied.
  assert kept == {
    "damaged": [b"{not json"],
    "not-a-list": [b'{"a": 1}'],
    "drifted": [legacy_before["drifted"]],
  }


@pytest.mark.parametrize("start", ["fresh", "schema_0013"])
def test_no_transcript_byte_is_lost_when_the_mirror_is_retired(tmp_path, monkeypatch, start):
  eng = previous_release_database(tmp_path, monkeypatch, start)
  expected = seed_every_kind(eng)
  before = legacy_values(eng)

  models.Base.metadata.create_all(bind=eng)  # This release's boot order.
  run_migrations(eng)

  assert_retired_exactly(eng, expected, before)
  # Every legacy value the migration did not keep as damage decodes to the
  # rows that now hold it: nothing the previous release could read is gone.
  with Session(eng) as db:
    for chat_id, raw in before.items():
      if chat_id in ("damaged", "not-a-list", "drifted"):
        continue
      legacy = json.loads(raw)
      assert canonical(rows.read_all(db, chat_id)) == canonical([] if legacy is None else legacy)
  assert RETIREMENT in {row["version"] for row in migrations.schema_migration_history(eng)}
  eng.dispose()


def test_readers_serve_converted_stragglers_exactly_as_they_were_read_before(tmp_path, monkeypatch):
  eng = previous_release_database(tmp_path, monkeypatch, "fresh")
  legacy = TYPED + [{"role": "assistant", "id": "a-9", "content": "last", "ts": 9}]
  insert_chat(eng, "straggler", mirror_of(legacy))
  run_migrations(eng)
  with Session(eng) as db:
    chat = db.get(models.Chat, "straggler")
    view = rows.history(chat)
    assert canonical(list(view)) == canonical(legacy)
    assert canonical(list(reversed(view))) == canonical(list(reversed(legacy)))
    assert rows.count(db, chat) == len(legacy)
    assert rows.at(db, chat, -1) == legacy[-1]
    assert rows.client_message_seq(db, chat, "c-1") == 0
    assert rows.assistant_index(db, chat, {"id": "a-1"}) == 1
    assert rows.max_timestamp(db, chat) == 9
    assert [body["attachments"] for body in rows.attachment_bodies(db, chat)] == [[{"name": "kept.txt"}]]
    assert [m.get("id") for m in rows.metadata(db, chat)] == [m.get("id") if isinstance(m, dict) else None
                                                               for m in legacy]
    # Search reaches the straggler's prose once its rows exist.
    assert [hit["id"] for hit in chat_search.search(db, "typed")] == ["straggler"]
  eng.dispose()


def test_an_interrupted_conversion_resumes_and_leaves_the_previous_release_whole(tmp_path, monkeypatch):
  eng = previous_release_database(tmp_path, monkeypatch, "fresh")
  expected = seed_every_kind(eng)
  before = legacy_values(eng)
  with eng.begin() as conn:  # The process dies while converting this chat.
    conn.execute(text(
      "CREATE TRIGGER fail_once BEFORE INSERT ON chat_transcript_state "
      "WHEN NEW.chat_id = 'reconvert' BEGIN SELECT RAISE(ABORT, 'injected crash'); END"))

  with pytest.raises(Exception, match="injected crash"):
    run_migrations(eng)

  # Earlier chats in id order converted durably; the failed chat's
  # transaction left nothing; a rollback would still read every legacy value.
  assert_previous_release_state_intact(eng, before)
  with eng.connect() as conn:
    marked = {chat_id for (chat_id,) in conn.execute(text("SELECT chat_id FROM chat_transcript_state"))}
    stale = [json.loads(body) for (body,) in conn.execute(text(
      "SELECT body FROM chat_messages WHERE chat_id = 'reconvert' ORDER BY seq"))]
  assert {"big-1", "damaged", "json-null"} <= marked and "reconvert" not in marked
  assert stale == [{"role": "user", "content": "old"}]
  assert RETIREMENT not in {row["version"] for row in migrations.schema_migration_history(eng)}

  with eng.begin() as conn:
    conn.execute(text("DROP TRIGGER fail_once"))
  run_migrations(eng)  # The next boot resumes.
  assert_retired_exactly(eng, expected, before)
  eng.dispose()


def test_an_interrupted_retirement_commits_nothing_and_resumes(tmp_path, monkeypatch):
  eng = previous_release_database(tmp_path, monkeypatch, "fresh")
  expected = seed_every_kind(eng)
  before = legacy_values(eng)
  with eng.begin() as conn:  # Fails inside the final, all-or-nothing transaction.
    conn.execute(text(
      "CREATE TRIGGER fail_once BEFORE INSERT ON chat_transcript_damage "
      "WHEN NEW.chat_id = 'drifted' BEGIN SELECT RAISE(ABORT, 'injected crash'); END"))

  with pytest.raises(Exception, match="injected crash"):
    run_migrations(eng)

  assert_previous_release_state_intact(eng, before)
  with eng.connect() as conn:
    unmarked = conn.execute(text(
      "SELECT COUNT(*) FROM chats c WHERE NOT EXISTS "
      "(SELECT 1 FROM chat_transcript_state s WHERE s.chat_id = c.id)")).scalar()
  assert unmarked == 0  # Every chat converted; the previous release reads rows.

  with eng.begin() as conn:
    conn.execute(text("DROP TRIGGER fail_once"))
  run_migrations(eng)
  assert_retired_exactly(eng, expected, before)
  migrations._retire_transcript_mirror(eng)  # Rerunning a finished retirement changes nothing.
  assert_retired_exactly(eng, expected, before)
  eng.dispose()


def test_too_little_disk_refuses_before_converting_anything(tmp_path, monkeypatch):
  import shutil
  from collections import namedtuple
  eng = previous_release_database(tmp_path, monkeypatch, "fresh")
  expected = seed_every_kind(eng)
  before = legacy_values(eng)
  usage = namedtuple("usage", "total used free")
  monkeypatch.setattr(shutil, "disk_usage", lambda _path: usage(1, 1, 10_000_000))

  with pytest.raises(RuntimeError, match="transcript_conversion_incomplete"):
    run_migrations(eng)
  assert_previous_release_state_intact(eng, before)
  with eng.connect() as conn:
    assert conn.execute(text("SELECT COUNT(*) FROM chat_messages WHERE chat_id = 'big-1'")).scalar() == 0

  monkeypatch.undo()
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  run_migrations(eng)
  assert_retired_exactly(eng, expected, before)
  eng.dispose()


def test_deleting_a_chat_after_retirement_removes_everything_derived(tmp_path, monkeypatch):
  eng = previous_release_database(tmp_path, monkeypatch, "fresh")
  seed_every_kind(eng)
  run_migrations(eng)
  with eng.begin() as conn:
    conn.execute(text("DELETE FROM chats WHERE id IN ('damaged', 'big-1')"))
  with eng.connect() as conn:
    for table in ("chat_messages", "chat_search_entries", "chat_transcript_damage"):
      assert conn.execute(text(
        f"SELECT COUNT(*) FROM {table} WHERE chat_id IN ('damaged', 'big-1')")).scalar() == 0, table
  eng.dispose()


def test_a_fresh_database_never_has_the_column_or_its_bookkeeping(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
  models.Base.metadata.create_all(bind=eng)
  run_migrations(eng)
  assert "messages" not in chat_columns(eng)
  assert not {"chat_transcript_state", "chat_search_docs"} & schema_names(eng, "table")
  assert mapped_schema_gaps(eng) == []
  with eng.connect() as conn:
    deleted = conn.execute(text(
      "SELECT sql FROM sqlite_master WHERE name = 'chats_deleted'")).scalar()
  assert "chat_transcript_state" not in deleted and "chat_search_docs" not in deleted
  eng.dispose()


def test_retiring_the_column_never_writes_the_freed_transcript_through_the_wal(tmp_path, monkeypatch):
  """This build zeroes freed pages by default; retiring a large column must
  not write all of it to the WAL again in its one transaction."""
  from sqlalchemy import event
  eng = previous_release_database(tmp_path, monkeypatch, "fresh")
  converted_chat(eng, "big", big_transcript(6_000_000, "wal"))
  path = eng.url.database
  eng.dispose()
  wal_engine = create_engine(f"sqlite:///{path}")

  @event.listens_for(wal_engine, "connect")
  def _wal(conn, _record):
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")

  with wal_engine.connect() as conn:
    assert conn.exec_driver_sql("PRAGMA secure_delete").scalar() in (0, 1)
    conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    legacy_bytes = conn.exec_driver_sql(
      "SELECT length(CAST(messages AS BLOB)) FROM chats WHERE id = 'big'").scalar()
  run_migrations(wal_engine)
  wal_bytes = Path(f"{path}-wal").stat().st_size
  assert "messages" not in chat_columns(wal_engine)
  assert wal_bytes < legacy_bytes // 10, (wal_bytes, legacy_bytes)
  with wal_engine.connect() as conn:
    assert conn.exec_driver_sql("PRAGMA secure_delete").scalar() in (0, 1)  # Restored.
  wal_engine.dispose()


def test_a_retirement_that_cannot_start_restores_secure_delete(tmp_path, monkeypatch):
  """The pooled connection must not keep FAST when the final transaction is refused."""
  eng = previous_release_database(tmp_path, monkeypatch, "fresh")
  converted_chat(eng, "converted", TYPED)
  path = eng.url.database
  eng.dispose()
  quick = create_engine(f"sqlite:///{path}", connect_args={"timeout": 0.05})
  with quick.connect() as conn:
    original = conn.exec_driver_sql("PRAGMA secure_delete").scalar()
  blocker = sqlite3.connect(path)
  blocker.execute("BEGIN IMMEDIATE")
  try:
    with pytest.raises(sqlite3.OperationalError, match="locked"):
      migrations._retire_transcript_mirror(quick)
  finally:
    blocker.rollback()
    blocker.close()
  with quick.connect() as conn:
    assert conn.exec_driver_sql("PRAGMA secure_delete").scalar() == original
  assert "messages" in chat_columns(quick)
  quick.dispose()
