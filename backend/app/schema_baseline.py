"""The schema a database needs that the models do not declare.

``create_all`` builds every mapped table, column, constraint and index. What
SQLAlchemy cannot express lives here, as SQLite DDL:

* ``chat_search_entries`` (titles at seq -1, prose rows) with its FTS5 index,
  which ``chat_search`` reads;
* the triggers that keep those entries current for every writer and remove a
  deleted chat's transcript-derived rows (``chats_deleted``; connections never
  enforce foreign keys);
* the triggers that keep each helper's newest run on its row
  (``Delegation.latest_run_id``) for every writer;
* the triggers that refuse an app without a slug and source directory, and a
  connector without a capability identity.

A new database gets this once, before its ledger records the upgrade floor
(``schema_migrations.run_migrations``). An existing database got the same
objects from the migrations that the floor replaced; boot reinstalls a missing
transcript trigger on any database (``ensure_transcript_triggers``).

Every statement is idempotent, so a first start cut off part-way simply runs
them again; the ledger records the floor only after all of them succeeded.
"""

import logging

# transcript_rows.PROSE: rows whose content is searchable prose.
_PROSE_FLAG = 32
# Titles are stored stripped, as search compares them.
_WHITESPACE = "char(32, 9, 10, 11, 12, 13)"

_PROSE_ENTRY = (
  "INSERT INTO chat_search_entries (chat_id, seq, ts, role, text) "
  "SELECT NEW.chat_id, NEW.seq, "
  "CASE WHEN json_type(NEW.ts) = 'integer' THEN CAST(NEW.ts AS INTEGER) END, "
  f"NEW.role, json_extract(NEW.body, '$.content') WHERE NEW.flags & {_PROSE_FLAG}; "
)
_TITLE_ENTRY = (
  "DELETE FROM chat_search_entries WHERE chat_id = NEW.id AND seq = -1; "
  "INSERT INTO chat_search_entries (chat_id, seq, text) "
  f"SELECT NEW.id, -1, trim(NEW.title, {_WHITESPACE}) "
  f"WHERE coalesce(trim(NEW.title, {_WHITESPACE}), '') <> ''; "
)
_APP_IDENTITY_MISSING = (
  "NEW.slug IS NULL OR length(trim(NEW.slug)) = 0 "
  "OR NEW.source_dir IS NULL OR length(trim(NEW.source_dir)) = 0"
)
_CONNECTOR_IDENTITY_MISSING = (
  "NEW.capability_id IS NULL OR length(trim(NEW.capability_id)) = 0"
)

SEARCH_SCHEMA = (
  "CREATE TABLE IF NOT EXISTS chat_search_entries ("
  "id INTEGER PRIMARY KEY, chat_id VARCHAR(64) NOT NULL, seq INTEGER NOT NULL, "
  "ts BIGINT, role TEXT, text TEXT NOT NULL)",
  "CREATE UNIQUE INDEX IF NOT EXISTS ix_chat_search_entries_position "
  "ON chat_search_entries (chat_id, seq)",
  "CREATE VIRTUAL TABLE IF NOT EXISTS chat_search_entries_fts USING fts5("
  "text, content='chat_search_entries', content_rowid='id', "
  "tokenize='unicode61 remove_diacritics 2')",
)

# Triggers that keep transcript-derived data correct for every writer. Losing
# one (a table rebuild drops a table's triggers) would silently leave search
# entries or a deleted chat's rows behind.
TRANSCRIPT_TRIGGERS = {
  "chat_search_entries_ai":
    "AFTER INSERT ON chat_search_entries BEGIN "
    "INSERT INTO chat_search_entries_fts(rowid, text) VALUES (NEW.id, NEW.text); END",
  "chat_search_entries_ad":
    "AFTER DELETE ON chat_search_entries BEGIN "
    "INSERT INTO chat_search_entries_fts(chat_search_entries_fts, rowid, text) "
    "VALUES ('delete', OLD.id, OLD.text); END",
  "chat_messages_ai": f"AFTER INSERT ON chat_messages BEGIN {_PROSE_ENTRY}END",
  "chat_messages_ad":
    "AFTER DELETE ON chat_messages BEGIN "
    "DELETE FROM chat_search_entries WHERE chat_id = OLD.chat_id AND seq = OLD.seq; END",
  "chat_messages_au":
    "AFTER UPDATE ON chat_messages BEGIN "
    "DELETE FROM chat_search_entries WHERE chat_id = OLD.chat_id AND seq = OLD.seq; "
    f"{_PROSE_ENTRY}END",
  "chats_title_ai": f"AFTER INSERT ON chats BEGIN {_TITLE_ENTRY}END",
  "chats_title_au": f"AFTER UPDATE OF title ON chats BEGIN {_TITLE_ENTRY}END",
  "chats_deleted":
    "AFTER DELETE ON chats BEGIN "
    "DELETE FROM chat_messages WHERE chat_id = OLD.id; "
    "DELETE FROM chat_search_entries WHERE chat_id = OLD.id; "
    "DELETE FROM chat_transcript_damage WHERE chat_id = OLD.id; END",
}

IDENTITY_TRIGGERS = {
  "apps_require_identity_insert":
    f"BEFORE INSERT ON apps WHEN {_APP_IDENTITY_MISSING} BEGIN "
    "SELECT RAISE(ABORT, 'apps require slug and source_dir'); END",
  "apps_require_identity_update":
    f"BEFORE UPDATE OF slug, source_dir ON apps WHEN {_APP_IDENTITY_MISSING} BEGIN "
    "SELECT RAISE(ABORT, 'apps require slug and source_dir'); END",
  "connectors_require_capability_insert":
    f"BEFORE INSERT ON connectors WHEN {_CONNECTOR_IDENTITY_MISSING} BEGIN "
    "SELECT RAISE(ABORT, 'connectors require capability_id'); END",
  "connectors_require_capability_update":
    f"BEFORE UPDATE OF capability_id ON connectors WHEN {_CONNECTOR_IDENTITY_MISSING} BEGIN "
    "SELECT RAISE(ABORT, 'connectors require capability_id'); END",
}

_HELPER_NEWEST_RUN = (
  "UPDATE delegations SET latest_run_id = ("
  "SELECT id FROM chat_runs WHERE chat_runs.chat_id = delegations.child_chat_id "
  "ORDER BY started_at DESC, id DESC LIMIT 1)"
)
HELPER_TRIGGERS = {
  "chat_runs_latest_ai":
    f"AFTER INSERT ON chat_runs BEGIN {_HELPER_NEWEST_RUN} WHERE child_chat_id = NEW.chat_id; END",
  "chat_runs_latest_au":
    f"AFTER UPDATE OF started_at ON chat_runs BEGIN {_HELPER_NEWEST_RUN} "
    "WHERE child_chat_id = NEW.chat_id; END",
  "chat_runs_latest_ad":
    f"AFTER DELETE ON chat_runs BEGIN {_HELPER_NEWEST_RUN} WHERE child_chat_id = OLD.chat_id; END",
  "delegations_latest_ai":
    f"AFTER INSERT ON delegations BEGIN {_HELPER_NEWEST_RUN} WHERE id = NEW.id; END",
}

# Triggers of the transcript storage that 0087/0123 retired. A first start of
# an older version cut off between those two leaves them behind; their tables
# are left alone (nothing reads them).
_RETIRED_TRIGGERS = ("chats_messages_written", "chat_search_docs_ai", "chat_search_docs_ad")


def _require_sqlite(eng) -> None:
  if eng.dialect.name != "sqlite":
    raise RuntimeError(f"Möbius requires SQLite; unsupported database: {eng.dialect.name}")


def install_baseline(conn) -> None:
  """Every object above, on a schema ``create_all`` has already built."""
  for statement in SEARCH_SCHEMA:
    conn.exec_driver_sql(statement)
  for name in _RETIRED_TRIGGERS:
    conn.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
  # Always the current body: an interrupted older first start may have left
  # one that also names its retired tables.
  conn.exec_driver_sql("DROP TRIGGER IF EXISTS chats_deleted")
  for name, body in {**TRANSCRIPT_TRIGGERS, **IDENTITY_TRIGGERS, **HELPER_TRIGGERS}.items():
    conn.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS {name} {body}")


def create_baseline_schema(eng) -> None:
  """Add what the models do not declare to a schema ``create_all`` built."""
  _require_sqlite(eng)
  with eng.begin() as conn:
    install_baseline(conn)


def ensure_transcript_triggers(eng) -> list[str]:
  """Reinstall missing transcript triggers; run on every boot.

  Writes made while one was missing left derived rows wrong, so those are
  then rebuilt. Returns the names found missing (normally none).
  """
  from sqlalchemy import inspect as sa_inspect

  if eng.dialect.name != "sqlite" or "chats" not in sa_inspect(eng).get_table_names():
    return []
  with eng.connect() as conn:
    present = {row[0] for row in conn.exec_driver_sql(
      "SELECT name FROM sqlite_master WHERE type = 'trigger'"
    )}
  missing = [name for name in TRANSCRIPT_TRIGGERS if name not in present]
  if missing:
    logging.getLogger(__name__).warning(
      "reinstalling missing transcript triggers: %s", ", ".join(missing),
    )
    with eng.begin() as conn:
      install_baseline(conn)
      _repair_transcript_derived_rows(conn)
  return missing


def _repair_transcript_derived_rows(conn) -> None:
  """Bring derived rows back in line after triggers were missing.

  Chats hard-deleted while ``chats_deleted`` was missing left their rows,
  search entries and damage records behind, and titles changed while a
  title trigger was missing left stale entries. Both are derived data, so
  they are removed and the title entries rebuilt from ``chats``; prose
  entries follow their rows.
  """
  for table in ("chat_messages", "chat_search_entries", "chat_transcript_damage"):
    conn.exec_driver_sql(
      f"DELETE FROM {table} WHERE chat_id NOT IN (SELECT id FROM chats)"
    )
  conn.exec_driver_sql("DELETE FROM chat_search_entries WHERE seq = -1")
  conn.exec_driver_sql(
    "INSERT INTO chat_search_entries (chat_id, seq, text) "
    f"SELECT id, -1, trim(title, {_WHITESPACE}) FROM chats "
    f"WHERE coalesce(trim(title, {_WHITESPACE}), '') <> ''"
  )
