"""Message rows are a chat's only transcript copy.

These tests pin the row write path (one small scalar update per changed chat
per commit, never a whole-transcript value), transaction lifecycle, search
entries kept by schema triggers, bounded reads, and the boot-time trigger
guard. Migration 0123's retirement of ``chats.messages`` is pinned in
test_transcript_mirror_retirement.py.
"""

import json
import re

import pytest
from sqlalchemy import create_engine, event, text

from app import chat_search, models, transcript_rows as rows
from app.chat_writer import create_chat
from app.database import SessionLocal, engine


def stored_rows(chat_id):
  with engine.connect() as conn:
    return [json.loads(body) for (body,) in conn.execute(text(
      "SELECT body FROM chat_messages WHERE chat_id = :id ORDER BY seq"), {"id": chat_id})]


def seed(chat_id="rows", messages=None, title="Row chat"):
  with SessionLocal() as db:
    db.add(create_chat(id=chat_id, title=title, messages=messages or []))
    db.commit()
  return chat_id


def count_body_decodes(monkeypatch):
  """Record every transcript body decode.

  SQLAlchemy caches a type's result processor on first use, so patching the
  method itself goes unseen; the decode's module-level json lookup does not.
  """
  from types import SimpleNamespace
  decoded = []
  monkeypatch.setattr(models, "json", SimpleNamespace(
    loads=lambda value: decoded.append(1) or json.loads(value), dumps=json.dumps,
  ))
  return decoded


def captured_statements():
  statements = []
  listener = lambda *a: statements.append(a[2])
  event.listen(engine, "before_cursor_execute", listener)
  return statements, lambda: event.remove(engine, "before_cursor_execute", listener)


# -- One write path ----------------------------------------------------------

def test_the_chats_table_has_no_transcript_column():
  with engine.connect() as conn:
    columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(chats)")}
  assert "messages" not in columns
  assert not hasattr(models.Chat, "legacy_messages")


def test_a_row_change_never_rewrites_a_whole_transcript_value():
  chat_id = seed(messages=[{"role": "user", "content": "x" * 50_000, "ts": i} for i in range(20)])
  statements, stop = captured_statements()
  try:
    with SessionLocal() as db:
      rows.append(db, chat_id, {"role": "assistant", "content": "short"})
      db.commit()
  finally:
    stop()
  chat_updates = [s for s in statements if s.startswith("UPDATE chats ")]
  assert chat_updates
  assert not any(re.search(r"(?<![_\w])messages\s*=", s) for s in chat_updates)
  # Committing never reads the chat's other bodies back.
  assert not any(s.startswith("SELECT body FROM chat_messages") for s in statements)


def test_every_row_change_moves_updated_at_and_has_messages():
  chat_id = seed(messages=[{"role": "user", "content": "a"}])
  with SessionLocal() as db:
    before = db.get(models.Chat, chat_id).updated_at
    rows.update_at(db, chat_id, 0, {"role": "user", "content": "edited"})
    db.commit()
    chat = db.get(models.Chat, chat_id)
    assert chat.updated_at > before
    rows.replace_all(db, chat_id, [])
    db.commit()
    db.expire_all()
    assert db.get(models.Chat, chat_id).has_messages is False


def test_a_rolled_back_change_leaves_rows_untouched():
  chat_id = seed(messages=[{"role": "user", "content": "kept"}])
  with SessionLocal() as db:
    rows.append(db, chat_id, {"role": "assistant", "content": "discarded"})
    db.rollback()
    db.commit()
  assert stored_rows(chat_id) == [{"role": "user", "content": "kept"}]


def test_replace_all_rewrites_only_changed_positions():
  chat_id = seed(messages=[{"role": "user", "content": str(i)} for i in range(4)])
  statements, stop = captured_statements()
  try:
    with SessionLocal() as db:
      rows.replace_all(db, chat_id, [
        {"role": "user", "content": "0"}, {"role": "user", "content": "changed"},
      ])
      db.commit()
  finally:
    stop()
  assert sum(s.startswith("UPDATE chat_messages") for s in statements) == 1
  assert sum(s.startswith("DELETE FROM chat_messages") for s in statements) == 1
  assert [m["content"] for m in stored_rows(chat_id)] == ["0", "changed"]


def test_rows_keep_every_json_value_exactly():
  typed = [
    {"role": "user", "content": "héllo ☃", "ts": 1, "cid": "c-1"},
    {"role": "assistant", "id": "a-1", "content": "floats", "ts": 2.0,
     "values": [1.0, -0.0, 1e308, 0.1, float("nan"), float("inf")]},
    {"role": "user", "content": "big", "ts": 3, "n": 2**63 + 1, "lone": "\ud800"},
    "a bare string item", 7, None,
  ]
  chat_id = seed(messages=typed)
  stored = stored_rows(chat_id)
  canonical = lambda value: json.dumps(value, sort_keys=True)
  assert canonical(stored) == canonical(typed)
  assert isinstance(stored[1]["ts"], float) and stored[2]["n"] == 2**63 + 1


def test_purge_removes_every_transcript_derived_row_without_foreign_keys():
  from datetime import timedelta
  from app.chat_retention import purge_expired_chat_tombstones
  from app.timeutil import now_naive_utc
  chat_id = seed(messages=[{"role": "user", "content": "purgeable words"}])
  with SessionLocal() as db:
    db.add(models.ChatTranscriptDamage(chat_id=chat_id, raw=b"x", error="e"))
    chat = db.get(models.Chat, chat_id)
    chat.deleted_at = now_naive_utc() - timedelta(days=30)
    db.commit()
    assert db.execute(text("PRAGMA foreign_keys")).scalar() == 0
    purge_expired_chat_tombstones(db)
  with engine.connect() as conn:
    for table in ("chat_messages", "chat_search_entries", "chat_transcript_damage"):
      assert conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar() == 0, table


def test_a_crash_inside_the_commit_hook_commits_nothing(monkeypatch):
  chat_id = seed(messages=[{"role": "user", "content": "before"}])
  original = rows._SCALARS
  monkeypatch.setattr(rows, "_SCALARS", text("SELECT no_such_function()"))
  with SessionLocal() as db:
    rows.append(db, chat_id, {"role": "assistant", "content": "lost"})
    with pytest.raises(Exception):
      db.commit()
    db.rollback()
  monkeypatch.setattr(rows, "_SCALARS", original)
  assert stored_rows(chat_id) == [{"role": "user", "content": "before"}]


# -- Search ---------------------------------------------------------------------

def test_search_entries_follow_every_row_change_and_title(db):
  chat_id = seed(messages=[{"role": "user", "content": "alpha words"}], title="Gamma title")
  assert [hit["id"] for hit in chat_search.search(db, "alpha")] == [chat_id]
  rows.update_at(db, chat_id, 0, {"role": "user", "content": "beta words"})
  db.commit()
  assert chat_search.search(db, "alpha") == []
  assert [hit["id"] for hit in chat_search.search(db, "beta")] == [chat_id]
  rows.replace_all(db, chat_id, [])
  db.commit()
  assert chat_search.search(db, "beta") == []
  db.get(models.Chat, chat_id).title = "Delta title"
  db.commit()
  assert chat_search.search(db, "gamma") == []
  assert [hit["id"] for hit in chat_search.search(db, "delta")] == [chat_id]


def test_search_never_drops_results_after_many_chats_change(db):
  ids = [seed(f"many-{i:02d}", messages=[{"role": "user", "content": "needle"}]) for i in range(25)]
  assert {hit["id"] for hit in chat_search.search(db, "needle", limit=50)} == set(ids)
  for chat_id in ids:
    rows.append(db, chat_id, {"role": "assistant", "content": "haystack"})
  db.commit()
  assert {hit["id"] for hit in chat_search.search(db, "haystack", limit=50)} == set(ids)


def test_search_survives_prose_with_a_lone_surrogate(db):
  chat_id = seed(messages=[{"role": "user", "content": "gamma \ud800 delta"}])
  hits = chat_search.search(db, "gamma")
  assert [hit["id"] for hit in hits] == [chat_id]


def test_search_no_longer_reports_unindexed_chats(client, auth):
  seed(messages=[{"role": "user", "content": "indexed prose"}])
  response = client.get("/api/chats/search?q=indexed", headers=auth)
  assert response.status_code == 200
  assert "X-Search-Unindexed-Chats" not in response.headers
  assert [hit["id"] for hit in response.json()] == ["rows"]


def test_title_entries_are_stripped(db):
  chat_id = seed(messages=[], title="  Padded title\n")
  text_value = db.execute(text(
    "SELECT text FROM chat_search_entries WHERE chat_id = :id AND seq = -1"), {"id": chat_id}).scalar()
  assert text_value == "Padded title"


def test_the_search_trigger_matches_the_prose_flag():
  import inspect
  from app import schema_migrations
  assert "prose_flag = 32" in inspect.getsource(schema_migrations._add_transcript_rows)
  assert rows.PROSE == 32


# -- Reads --------------------------------------------------------------------

def test_a_view_raises_for_a_position_that_has_since_vanished():
  chat_id = seed(messages=[{"role": "user", "content": str(i)} for i in range(3)])
  with SessionLocal() as reader:
    view = rows.history(reader.get(models.Chat, chat_id))
    assert len(view) == 3
    with SessionLocal() as writer:
      rows.replace_all(writer, chat_id, [{"role": "user", "content": "0"}])
      writer.commit()
    with pytest.raises(IndexError):
      view[2]
    assert [m["content"] for m in view] == ["0"]


def test_cid_lookup_and_timestamp_helpers_never_decode_history(monkeypatch):
  chat_id = seed(messages=[{"role": "user", "content": "x" * 1000, "ts": i, "cid": f"c{i}"}
                           for i in range(50)])
  decoded = count_body_decodes(monkeypatch)
  with SessionLocal() as db:
    assert rows.client_message_seq(db, chat_id, "c7") == 7
    assert rows.max_timestamp(db, chat_id) == 49
  assert decoded == []  # Lookups read projections and raw ts text only.


def test_upload_release_reads_only_rows_that_name_attachments(monkeypatch):
  """Cancelling a queued message never decodes the rest of the history."""
  from app.upload_lifecycle import release_uploads
  card = {"role": "assistant", "ts": 50, "blocks": [
    {"type": "question", "question_id": "q", "attachments": [{"name": "shown.txt"}]},
  ]}
  chat_id = seed(messages=[*({"role": "user", "content": "x" * 1000, "ts": i} for i in range(50)),
                           card, {"role": "user", "ts": 51, "attachments": [{"name": "sent.txt"}]}])
  decoded = count_body_decodes(monkeypatch)
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id)
    chat.uploads = [{"name": name, "claimed": True} for name in ("shown.txt", "sent.txt", "gone.txt")]
    release_uploads(chat, [{"attachments": [{"name": n} for n in ("shown.txt", "sent.txt", "gone.txt")]}])
    assert {u["name"]: u["claimed"] for u in chat.uploads} == {
      "shown.txt": True, "sent.txt": True, "gone.txt": False,
    }
  assert len(decoded) == 2  # Only the two rows that name a file.


def test_cid_less_legacy_user_rows_match_their_derived_identity():
  chat_id = seed(messages=[{"role": "user", "content": "old", "ts": 5}])
  with SessionLocal() as db:
    assert rows.client_message_seq(db, chat_id, "legacy-5") == 0
    assert "cid" not in rows.metadata(db, chat_id)[0]


def test_iteration_never_yields_more_than_its_length():
  chat_id = seed(messages=[{"role": "user", "content": "0"}])
  with SessionLocal() as reader:
    view = rows.history(reader.get(models.Chat, chat_id))
    with SessionLocal() as writer:
      rows.append(writer, chat_id, {"role": "user", "content": "1"})
      writer.commit()
    assert len(list(view)) == len(view) == 1
    assert len(list(reversed(view))) == 1


def test_readers_of_a_chat_created_in_the_same_session_see_its_rows():
  with SessionLocal() as db:
    chat = create_chat(id="unflushed", title="New", messages=[{"role": "user", "content": "hi"}])
    db.add(chat)
    assert rows.count(db, chat) == 1
    assert rows.read_all(db, chat) == [{"role": "user", "content": "hi"}]
    db.rollback()


# -- Transaction lifecycle ----------------------------------------------------

def test_a_rolled_back_savepoint_never_drops_an_earlier_change():
  chat_id = seed(messages=[{"role": "user", "content": "first"}])
  with SessionLocal() as db:
    rows.append(db, chat_id, {"role": "assistant", "content": "kept"})
    nested = db.begin_nested()
    db.get(models.Chat, chat_id).title = "rolled back"
    nested.rollback()
    db.commit()
  assert [m["content"] for m in stored_rows(chat_id)] == ["first", "kept"]
  with SessionLocal() as db:
    assert db.get(models.Chat, chat_id).has_messages is True


def test_a_failed_then_retried_commit_still_settles(monkeypatch):
  chat_id = seed(messages=[])
  real = rows._SCALARS
  with SessionLocal() as db:
    rows.append(db, chat_id, {"role": "user", "content": "two"})
    monkeypatch.setattr(rows, "_SCALARS", text("SELECT no_such_function()"))
    with pytest.raises(Exception):
      db.commit()
    monkeypatch.setattr(rows, "_SCALARS", real)
    db.commit()  # The same transaction, retried.
  assert [m["content"] for m in stored_rows(chat_id)] == ["two"]
  with SessionLocal() as db:
    assert db.get(models.Chat, chat_id).has_messages is True


def test_closing_a_session_forgets_its_changed_chats():
  chat_id = seed(messages=[])
  db = SessionLocal()
  rows.append(db, chat_id, {"role": "user", "content": "never committed"})
  db.close()
  assert rows._DIRTY not in db.info
  assert stored_rows(chat_id) == []


def test_a_failed_commit_never_loses_a_new_chats_initial_transcript(monkeypatch):
  real = rows._SCALARS
  chat = create_chat(id="retried", title="Retried", messages=[{"role": "user", "content": "kept"}])
  db = SessionLocal()
  db.add(chat)
  monkeypatch.setattr(rows, "_SCALARS", text("SELECT no_such_function()"))
  with pytest.raises(Exception):
    db.commit()
  db.rollback()
  monkeypatch.setattr(rows, "_SCALARS", real)
  db.add(chat)  # The caller retries with the same object.
  db.commit()
  db.close()
  assert stored_rows("retried") == [{"role": "user", "content": "kept"}]


def test_projections_are_total_over_arbitrary_json():
  odd = {"role": ["x"], "content": {"a": 1}, "hidden": [1], "cid": ["c"], "id": {"k": 1},
         "ts": [1], "blocks": [{"type": "tool", "tool": ["x"], "edit_preview": "no"}, 5, None]}
  attrs = rows.attributes(odd)
  assert attrs["flags"] & rows.HIDDEN and attrs["role"] is None
  for body in (odd, [], "s", 1, None, {"blocks": "notalist"}):
    rows.attributes(body)


# -- Schema --------------------------------------------------------------------

def test_the_migration_creates_the_same_transcript_tables_as_the_models(tmp_path):
  from app.database import Base
  from app.schema_migrations import _add_transcript_rows
  import re
  def schema(eng):
    with eng.connect() as conn:
      return sorted(re.sub(r"\s*([(),])\s*", r"\1", " ".join(sql.split())) for (sql,) in conn.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type IN ('table', 'index') AND tbl_name IN "
        "('chat_messages', 'chat_transcript_damage') AND sql IS NOT NULL"))
  by_models = create_engine(f"sqlite:///{tmp_path / 'models.db'}")
  Base.metadata.create_all(by_models)
  by_migration = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
  with by_migration.begin() as conn:
    conn.exec_driver_sql("CREATE TABLE chats (id VARCHAR(64) PRIMARY KEY, title TEXT, messages JSON NOT NULL)")
  _add_transcript_rows(by_migration)
  strip = lambda statements: [s.replace("IF NOT EXISTS ", "") for s in statements]
  assert strip(schema(by_migration)) == strip(schema(by_models))


def test_every_migration_leaves_the_transcript_triggers_in_place(tmp_path):
  from app.database import Base
  from app.schema_baseline import TRANSCRIPT_TRIGGERS
  from app.schema_migrations import run_migrations
  fresh = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
  Base.metadata.create_all(fresh)
  run_migrations(fresh)
  with fresh.connect() as conn:
    present = {row[0] for row in conn.exec_driver_sql(
      "SELECT name FROM sqlite_master WHERE type = 'trigger'")}
  assert set(TRANSCRIPT_TRIGGERS) <= present
  assert "chats_messages_written" not in present


def test_trigger_repair_removes_what_deleted_chats_left_and_refreshes_titles():
  from app.schema_baseline import ensure_transcript_triggers
  kept = seed("kept", messages=[{"role": "user", "content": "kept prose"}], title="Old")
  gone = seed("gone", messages=[{"role": "user", "content": "gone prose"}], title="Gone")
  with engine.begin() as conn:
    conn.exec_driver_sql("DROP TRIGGER chats_deleted")
    conn.exec_driver_sql("DROP TRIGGER chats_title_au")
    conn.exec_driver_sql("DELETE FROM chats WHERE id = 'gone'")
    conn.exec_driver_sql("UPDATE chats SET title = 'New' WHERE id = 'kept'")
  assert sorted(ensure_transcript_triggers(engine)) == ["chats_deleted", "chats_title_au"]
  assert ensure_transcript_triggers(engine) == []
  with engine.connect() as conn:
    for table in ("chat_messages", "chat_search_entries"):
      assert conn.execute(text(f"SELECT COUNT(*) FROM {table} WHERE chat_id = :id"),
                          {"id": gone}).scalar() == 0, table
    assert conn.execute(text(
      "SELECT text FROM chat_search_entries WHERE chat_id = :id AND seq = -1"), {"id": kept},
    ).scalar() == "New"
    tables = {row[0] for row in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "chat_transcript_state" not in tables
  assert stored_rows(kept) == [{"role": "user", "content": "kept prose"}]
  # The reinstalled cleanup trigger works.
  with engine.begin() as conn:
    conn.exec_driver_sql("DELETE FROM chats WHERE id = 'kept'")
  assert stored_rows(kept) == []
