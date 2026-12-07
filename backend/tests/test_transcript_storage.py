"""Per-message transcript storage: rows are the only copy of a transcript.

These tests pin what the commit hook, the schema triggers and the readers
guarantee: a commit refreshes the chat's scalars with its rows, search entries
and purge cleanup follow every writer, and lookups never decode ordinary
bodies. Release 2 removed the whole-transcript column these tests once
compared the rows with (see test_transcript_mirror_drop.py).
"""

import asyncio
import json
import math
import threading

import pytest
from sqlalchemy import event, text

from app import chat_search, chat_writer, models, transcript_rows as rows
from app.chat_writer import create_chat
from app.database import SessionLocal, engine


TYPED = [
  {"role": "user", "content": "héllo ☃", "ts": 1, "cid": "c-1"},
  {"role": "assistant", "id": "a-1", "content": "floats", "ts": 2,
   "blocks": [{"type": "text", "content": "x"}], "values": [1.0, -0.0, 1e308, 0.1]},
  {"role": "user", "content": "big", "ts": 3, "n": 2**63 + 1, "lone": "\ud800"},
  "a bare string item",
  7,
  None,
  {"role": "assistant", "hidden": True, "content": "hidden reminder", "ts": 4},
]


def canonical(value):
  return json.dumps(value, sort_keys=True)


def stored_rows(chat_id):
  with engine.connect() as conn:
    return [json.loads(body) for (body,) in conn.execute(text(
      "SELECT body FROM chat_messages WHERE chat_id = :id ORDER BY seq"), {"id": chat_id})]


def seed(chat_id="stored", messages=None, title="Stored chat"):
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


def sql_statements():
  """Collect every statement the engine executes until ``stop()``."""
  statements = []
  listener = lambda *a: statements.append(a[2])
  event.listen(engine, "before_cursor_execute", listener)

  def stop():
    event.remove(engine, "before_cursor_execute", listener)
    return statements

  return stop


# -- One write path ----------------------------------------------------------

def test_rows_keep_every_json_type_exactly():
  chat_id = seed(messages=TYPED[:2])
  with SessionLocal() as db:
    rows.append_many(db, chat_id, TYPED[2:])
    db.commit()
  stored = stored_rows(chat_id)
  assert canonical(stored) == canonical(TYPED)
  assert math.copysign(1, stored[1]["values"][1]) == -1  # -0.0 survives
  assert stored[2]["n"] == 2**63 + 1
  assert stored[2]["lone"] == "\ud800"


def test_every_row_change_moves_updated_at_and_has_messages():
  chat_id = seed(messages=[{"role": "user", "content": "a"}])
  with SessionLocal() as db:
    before = db.get(models.Chat, chat_id).updated_at
    rows.update_at(db, chat_id, 0, {"role": "user", "content": "edited"})
    db.commit()
    chat = db.get(models.Chat, chat_id)
    assert chat.updated_at > before
    assert chat.has_messages is True
    rows.replace_all(db, chat_id, [])
    db.commit()
    db.expire_all()
    assert db.get(models.Chat, chat_id).has_messages is False


def test_a_rolled_back_change_leaves_rows_and_scalars_untouched():
  chat_id = seed(messages=[{"role": "user", "content": "kept"}])
  with SessionLocal() as db:
    stamp = db.get(models.Chat, chat_id).updated_at
    rows.append(db, chat_id, {"role": "assistant", "content": "discarded"})
    db.rollback()
    db.commit()
    assert db.get(models.Chat, chat_id).updated_at == stamp
  assert stored_rows(chat_id) == [{"role": "user", "content": "kept"}]


def test_replace_all_rewrites_only_changed_positions():
  chat_id = seed(messages=[{"role": "user", "content": str(i)} for i in range(4)])
  stop = sql_statements()
  try:
    with SessionLocal() as db:
      rows.replace_all(db, chat_id, [
        {"role": "user", "content": "0"}, {"role": "user", "content": "changed"},
      ])
      db.commit()
  finally:
    statements = stop()
  assert sum(s.startswith("UPDATE chat_messages") for s in statements) == 1
  assert sum(s.startswith("DELETE FROM chat_messages") for s in statements) == 1
  assert [m["content"] for m in stored_rows(chat_id)] == ["0", "changed"]


def test_a_chat_changed_in_the_session_that_created_it_keeps_dense_positions():
  """A chat's initial rows are written at flush; a mutation made before that
  flush must follow them, never reuse their positions."""
  with SessionLocal() as db:
    chat = create_chat(id="same-session", title="New", messages=[
      {"role": "user", "content": "first"}, {"role": "assistant", "content": "second"}])
    db.add(chat)
    assert rows.append(db, chat, {"role": "user", "content": "third"}) == 2
    rows.replace_all(db, chat, [
      {"role": "user", "content": "first"}, {"role": "assistant", "content": "second"},
      {"role": "user", "content": "third"}, {"role": "assistant", "content": "fourth"}])
    db.commit()
  assert [m["content"] for m in stored_rows("same-session")] == [
    "first", "second", "third", "fourth"]
  with SessionLocal() as db:
    assert db.get(models.Chat, "same-session").has_messages is True


def test_a_rolled_back_savepoint_never_drops_an_earlier_change():
  chat_id = seed(messages=[])
  with SessionLocal() as db:
    rows.append(db, chat_id, {"role": "assistant", "content": "kept"})
    nested = db.begin_nested()
    db.get(models.Chat, chat_id).title = "rolled back"
    nested.rollback()
    db.commit()
    db.expire_all()
    assert db.get(models.Chat, chat_id).has_messages is True
  assert [m["content"] for m in stored_rows(chat_id)] == ["kept"]


def test_a_failed_then_retried_commit_still_refreshes_the_scalars(monkeypatch):
  chat_id = seed(messages=[])
  real = rows._SCALARS
  with SessionLocal() as db:
    rows.append(db, chat_id, {"role": "user", "content": "one"})
    monkeypatch.setattr(rows, "_SCALARS", text("SELECT no_such_function()"))
    with pytest.raises(Exception):
      db.commit()
    monkeypatch.setattr(rows, "_SCALARS", real)
    db.commit()  # The same transaction, retried.
    db.expire_all()
    assert db.get(models.Chat, chat_id).has_messages is True
  assert [m["content"] for m in stored_rows(chat_id)] == ["one"]


def test_a_crash_inside_the_commit_hook_commits_nothing(monkeypatch):
  chat_id = seed(messages=[{"role": "user", "content": "before"}])
  monkeypatch.setattr(rows, "_SCALARS", text("SELECT no_such_function()"))
  with SessionLocal() as db:
    rows.append(db, chat_id, {"role": "assistant", "content": "lost"})
    with pytest.raises(Exception):
      db.commit()
    db.rollback()
  assert stored_rows(chat_id) == [{"role": "user", "content": "before"}]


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


def test_closing_a_session_forgets_its_changed_chats():
  chat_id = seed(messages=[])
  db = SessionLocal()
  rows.append(db, chat_id, {"role": "user", "content": "never committed"})
  db.close()
  assert rows._DIRTY not in db.info
  assert stored_rows(chat_id) == []


def test_a_command_that_commits_nothing_never_holds_the_write_lock():
  """A no-op command left SQLite's write transaction open until the next one."""
  with SessionLocal() as db:
    db.add(create_chat(id="lock-probe", title="Lock", messages=[
      {"role": "user", "content": "hi", "ts": 1, "cid": "dup"}]))
    db.commit()
  writer = chat_writer.get_writer()
  # A duplicate append: the writer reads, finds the cid, and returns.
  chat_writer.wait_ack(writer.submit(chat_writer.AppendPending(
    chat_id="lock-probe", user_msg={"role": "user", "content": "hi", "cid": "dup"})))
  driver = writer._db.connection().connection.driver_connection
  assert not driver.in_transaction
  # Another connection can write at once.
  with engine.begin() as conn:
    conn.execute(text("UPDATE chats SET title = 'free' WHERE id = 'lock-probe'"))


# -- Purge and search ---------------------------------------------------------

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


def test_title_entries_are_stripped(db):
  chat_id = seed(messages=[], title="  Padded title\n")
  text_value = db.execute(text(
    "SELECT text FROM chat_search_entries WHERE chat_id = :id AND seq = -1"), {"id": chat_id}).scalar()
  assert text_value == "Padded title"


def test_the_search_trigger_matches_the_prose_flag():
  import inspect
  from app import schema_migrations
  assert "prose_flag = 32" in inspect.getsource(schema_migrations._add_transcript_rows)
  assert "NEW.flags & 32;" in schema_migrations._REPAIR_PROSE_ENTRY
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


def test_iteration_never_yields_more_than_its_length():
  chat_id = seed(messages=[{"role": "user", "content": "0"}])
  with SessionLocal() as reader:
    view = rows.history(reader.get(models.Chat, chat_id))
    with SessionLocal() as writer:
      rows.append(writer, chat_id, {"role": "user", "content": "1"})
      writer.commit()
    assert len(list(view)) == len(view) == 1
    assert len(list(reversed(view))) == 1


def test_readers_on_any_thread_never_wait_for_the_writer(monkeypatch):
  """Worker threads, the event loop and a session inside its own write
  transaction all read a chat's rows directly."""
  chat_id = seed(messages=[{"role": "user", "content": "stored"}])
  monkeypatch.setattr(chat_writer, "get_writer", lambda: pytest.fail("a reader used the writer"))
  result = {}

  def read():
    with SessionLocal() as db:
      result["worker"] = list(rows.history(db.get(models.Chat, chat_id)))

  worker = threading.Thread(target=read)
  worker.start()
  worker.join()

  async def on_loop():
    with SessionLocal() as db:
      return (list(rows.history(db.get(models.Chat, chat_id))),
              rows.client_message_seq(db, chat_id, "legacy-5"), rows.max_timestamp(db, chat_id))

  result["loop"], _seq, _stamp = asyncio.run(on_loop())
  other = seed("other", messages=[])
  with SessionLocal() as db:
    db.get(models.Chat, other).title = "holds a write lock"
    db.flush()
    result["in_transaction"] = rows.read_all(db, chat_id)
    db.rollback()
  expected = [{"role": "user", "content": "stored"}]
  assert result == {"worker": expected, "loop": expected, "in_transaction": expected}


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


def test_cid_less_user_rows_match_their_derived_identity():
  chat_id = seed(messages=[{"role": "user", "content": "old", "ts": 5}])
  with SessionLocal() as db:
    assert rows.client_message_seq(db, chat_id, "legacy-5") == 0
    assert "cid" not in rows.metadata(db, chat_id)[0]


def test_projections_are_total_over_arbitrary_json():
  odd = {"role": ["x"], "content": {"a": 1}, "hidden": [1], "cid": ["c"], "id": {"k": 1},
         "ts": [1], "blocks": [{"type": "tool", "tool": ["x"], "edit_preview": "no"}, 5, None]}
  attrs = rows.attributes(odd)
  assert attrs["flags"] & rows.HIDDEN and attrs["role"] is None
  for body in (odd, [], "s", 1, None, {"blocks": "notalist"}):
    rows.attributes(body)
