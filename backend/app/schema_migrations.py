"""Database upgrades above the upgrade floor, and the ORM/live-schema check.

This module owns every operation that changes or validates schema history.
``database.py`` owns only engine/session plumbing and ``Base``; the schema the
models do not declare is ``schema_baseline``.

The ledger (``schema_migrations``) records each completed migration by its
permanent ID. Migrations at or below the upgrade floor (``data_floor``) are
deleted: every database this version accepts already ran them, and a new one
records their IDs once it has its baseline. Their ledger rows are never
removed. Append new work at the end of ``_SCHEMA_MIGRATIONS``; never edit or
reorder a published entry (``backend/scripts/check-schema-migrations.py``).
"""

import json
from datetime import UTC, datetime
from pathlib import Path

from app.data_floor import FLOOR_MIGRATIONS, FLOOR_VERSION, holds_saved_data
from app.database import Base
from app.schema_baseline import install_baseline


def mapped_schema_gaps(eng) -> list[str]:
  """Mapped columns/tables the live database lacks (``table.column``).

  Runs after ``create_all`` + migrations, so any gap is a written-code bug
  (a declared column with no migration), not a pending upgrade. Such a gap
  is invisible at boot and fatal at first query — the 2026-08-04 outage
  hung every chat turn on one missing ``apps`` column while the container
  reported healthy.
  """
  from sqlalchemy import inspect as sa_inspect

  inspector = sa_inspect(eng)
  live_tables = set(inspector.get_table_names())
  gaps: list[str] = []
  for table in Base.metadata.sorted_tables:
    if table.name not in live_tables:
      gaps.append(f"{table.name} (missing table)")
      continue
    live = {column["name"] for column in inspector.get_columns(table.name)}
    gaps.extend(
      f"{table.name}.{column.name}"
      for column in table.columns
      if column.name not in live
    )
  return gaps


def _add_goal_room_texts(eng) -> None:
  """Record which texts of a Goal a shared project's own agent wrote. Those of
  existing Goals stay unmarked, so that agent is given none of them."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_goals" not in inspector.get_table_names():
    return
  if "room_texts" not in {c["name"] for c in inspector.get_columns("chat_goals")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE chat_goals ADD COLUMN room_texts JSON"))


def _add_chat_run_room(eng) -> None:
  """Record which turns ran in a shared project's room: of earlier ones, all in
  a member's own chat, and those since a chat's saved place in the room its
  project still is. Others stay unmarked: no room reads the notes they wrote."""
  from sqlalchemy import DateTime, inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if "chat_runs" not in tables:
    return
  with eng.begin() as conn:
    if "room_project_id" not in {c["name"] for c in inspector.get_columns("chat_runs")}:
      conn.execute(text("ALTER TABLE chat_runs ADD COLUMN room_project_id VARCHAR(64)"))
    if not {"chats", "projects", "project_members", "project_guest_chats"} <= tables:
      return
    conn.execute(text(
      "UPDATE chat_runs SET room_project_id = "
      "(SELECT project_id FROM chats WHERE chats.id = chat_runs.chat_id) "
      "WHERE chat_id IN (SELECT chat_id FROM project_guest_chats)"
    ))
    chats = conn.execute(text(
      "SELECT c.id, c.project_id, c.room_start, MIN(m.joined_at) AS since FROM chats c "
      "JOIN projects p ON p.id = c.project_id JOIN project_members m ON m.project_id = p.id "
      "WHERE c.room_start IS NOT NULL AND c.created_by_app_id IS NULL "
      "AND (p.trusted_at IS NULL OR m.revoked_at IS NULL OR m.revoked_at >= p.trusted_at) "
      "GROUP BY c.id, c.project_id, c.room_start"
    ).columns(since=DateTime)).all()
    for chat_id, project_id, saved, since in chats:
      start = json.loads(saved) or {}
      if start.get("run") and start.get("access") == f"{project_id}@{since.isoformat()}":
        conn.execute(text(
          "UPDATE chat_runs SET room_project_id = :project WHERE chat_id = :chat "
          "AND started_at >= (SELECT started_at FROM chat_runs WHERE id = :run)"
        ), {"project": project_id, "chat": chat_id, "run": start["run"]})


def _add_notification_progress(eng) -> None:
  """Let one history row follow running work (models.Notification.progress)."""
  from sqlalchemy import inspect as sa_inspect, text

  if "notifications" not in sa_inspect(eng).get_table_names():
    return
  columns = {c["name"] for c in sa_inspect(eng).get_columns("notifications")}
  with eng.begin() as conn:
    for name, kind in (("tag", "VARCHAR(128)"), ("progress", "JSON")):
      if name not in columns:
        conn.execute(text(f"ALTER TABLE notifications ADD COLUMN {name} {kind} NULL"))


def _index_live_drawer_work(eng) -> None:
  """Let the drawer's chat list read what is live instead of all history.

  Adds each helper's newest run (``schema_baseline.HELPER_TRIGGERS`` maintains
  it) and the indexes over the few rows such a list needs: Recents in its
  order, a chat's newest run, and the results and waits still owed.
  ``ix_chat_runs_latest`` starts with ``chat_id``, so it replaces that index.
  Recents sorts by ``activity_at`` alone, so a chat without one gets the time
  the list showed it under. Idempotent.
  """
  from sqlalchemy import inspect as sa_inspect

  inspector = sa_inspect(eng)
  if not {
    "chats", "chat_runs", "delegations", "chat_goals", "chat_waits", "chat_failure_activity",
  } <= set(inspector.get_table_names()):
    return
  newest_run = (
    "UPDATE delegations SET latest_run_id = ("
    "SELECT id FROM chat_runs WHERE chat_runs.chat_id = delegations.child_chat_id "
    "ORDER BY started_at DESC, id DESC LIMIT 1)"
  )
  statements = [
    "CREATE INDEX IF NOT EXISTS ix_chats_recents ON chats (deleted_at, archived_at, "
    "pinned_at, activity_at, id, created_by_app_id, agent_settings_json, pending_question_id)",
    "CREATE INDEX IF NOT EXISTS ix_chats_always_listed ON chats "
    "(deleted_at, pinned_at, pending_question_id, id) "
    "WHERE pinned_at IS NOT NULL OR pending_question_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_chat_failure_activity_unseen ON chat_failure_activity "
    "(chat_id, activity_version) WHERE unseen IS 1",
    "CREATE INDEX IF NOT EXISTS ix_chat_runs_latest ON chat_runs (chat_id, started_at, id)",
    "DROP INDEX IF EXISTS ix_chat_runs_chat_id",
    "CREATE INDEX IF NOT EXISTS ix_delegations_owed_result ON delegations "
    "(cancelled_at, source_work_id, parent_chat_id) WHERE notify_parent_on_complete IS 1 "
    "AND (delivered_run_id IS NULL OR delivered_run_id != latest_run_id)",
    "CREATE INDEX IF NOT EXISTS ix_chat_goals_status ON chat_goals (status)",
    "CREATE INDEX IF NOT EXISTS ix_chat_waits_undelivered ON chat_waits "
    "(resume_delivered_at, result_disposition, status)",
    *(f"CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} BEGIN {newest_run} WHERE {rows}; END"
      for name, event, rows in (
        ("chat_runs_latest_ai", "INSERT ON chat_runs", "child_chat_id = NEW.chat_id"),
        ("chat_runs_latest_au", "UPDATE OF started_at ON chat_runs", "child_chat_id = NEW.chat_id"),
        ("chat_runs_latest_ad", "DELETE ON chat_runs", "child_chat_id = OLD.chat_id"),
        ("delegations_latest_ai", "INSERT ON delegations", "id = NEW.id"),
      )),
    newest_run,
    "UPDATE chats SET activity_at = coalesce(updated_at, created_at) WHERE activity_at IS NULL",
  ]
  if "latest_run_id" not in {c["name"] for c in inspector.get_columns("delegations")}:
    statements.insert(0, "ALTER TABLE delegations ADD COLUMN latest_run_id VARCHAR(64)")
  with eng.begin() as connection:
    for statement in statements:
      connection.exec_driver_sql(statement)


def _add_chat_embed_guest_member(eng) -> None:
  """Let a shared chat's guest hold an embedded-chat session. Idempotent.

  ``chat_share_members`` is a new table ``create_all`` makes before
  migrations run; SQLite adds a nullable referencing column in place."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_embed_grants" not in set(inspector.get_table_names()):
    return
  columns = {c["name"] for c in inspector.get_columns("chat_embed_grants")}
  with eng.begin() as conn:
    if "chat_share_member_id" not in columns:
      conn.execute(text(
        "ALTER TABLE chat_embed_grants ADD COLUMN chat_share_member_id VARCHAR(64) "
        "REFERENCES chat_share_members(id) ON DELETE CASCADE"
      ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_chat_embed_grants_chat_share_member_id "
      "ON chat_embed_grants (chat_share_member_id)"
    ))


def _add_chat_run_started_by_guests(eng) -> None:
  """Mark the turns that are guests' alone, the only ones a guest's Stop may
  end. Idempotent. Nullable: an older run reads as not one of them."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in set(inspector.get_table_names()):
    return
  if "started_by_guests" not in {c["name"] for c in inspector.get_columns("chat_runs")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE chat_runs ADD COLUMN started_by_guests BOOLEAN"))


def _add_chat_share_member_pass(eng) -> None:
  """Know when each guest's pass ends. Idempotent.

  Only an install that ran shared chats before has the table without these
  columns. The passes it gave out lasted 30 days from joining."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_share_members" not in set(inspector.get_table_names()):
    return
  columns = {c["name"] for c in inspector.get_columns("chat_share_members")}
  with eng.begin() as conn:
    if "pass_expires_at" not in columns:
      conn.execute(text("ALTER TABLE chat_share_members ADD COLUMN pass_expires_at DATETIME"))
    if "pass_owner_epoch" not in columns:
      conn.execute(text("ALTER TABLE chat_share_members ADD COLUMN pass_owner_epoch INTEGER"))
    conn.execute(text(
      "UPDATE chat_share_members SET (pass_expires_at, pass_owner_epoch) = ("
      "SELECT strftime('%Y-%m-%d %H:%M:%f000', i.consumed_at, '+30 days'), i.owner_epoch "
      "FROM chat_share_invites i WHERE i.member_id = chat_share_members.id "
      "AND i.consumed_at IS NOT NULL ORDER BY i.consumed_at DESC LIMIT 1) "
      "WHERE joined_at IS NOT NULL AND pass_expires_at IS NULL"
    ))


def _end_shares_of_left_projects(eng) -> None:
  """Everyone had left these projects before leaving ended the owner's shares
  (``project_guest_chats.end_owner_sharing``). A chat shared after the last
  person left was meant for whoever comes next."""
  from sqlalchemy import inspect as sa_inspect, text

  if not {"project_shared_chats", "project_members", "chats"} <= set(sa_inspect(eng).get_table_names()):
    return
  people = "FROM project_members AS m WHERE m.project_id = c.project_id"
  with eng.begin() as conn:
    conn.execute(text(
      "DELETE FROM project_shared_chats WHERE chat_id IN ("
      "SELECT c.id FROM chats AS c JOIN project_shared_chats AS s ON s.chat_id = c.id "
      f"WHERE NOT EXISTS (SELECT 1 {people} AND m.revoked_at IS NULL) "
      f"AND s.shared_at <= (SELECT max(m.revoked_at) {people}))"
    ))


def _add_received_chat_last_wrote(eng) -> None:
  """Know when the owner last wrote in a chat someone shared with her.

  ``received_chat_invites`` is a new table ``create_all`` makes; only an
  install that received a chat before has it without this column."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "received_chat_invites" not in set(inspector.get_table_names()):
    return
  if "last_wrote_at" not in {c["name"] for c in inspector.get_columns("received_chat_invites")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE received_chat_invites ADD COLUMN last_wrote_at DATETIME"))


def _add_received_chat_agent_chat(eng) -> None:
  """Link a chat someone shared with the owner to her own agent's chat, with
  how much of it was posted there."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "received_chat_invites" not in set(inspector.get_table_names()):
    return
  held = {c["name"] for c in inspector.get_columns("received_chat_invites")}
  with eng.begin() as conn:
    for name, kind in (
      ("agent_chat_id", "VARCHAR(64)"),
      ("agent_posted_seq", "INTEGER NOT NULL DEFAULT 0"),
      ("agent_unposted", "BOOLEAN NOT NULL DEFAULT 0"),
    ):
      if name not in held:
        conn.execute(text(f"ALTER TABLE received_chat_invites ADD COLUMN {name} {kind}"))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_received_chat_invites_agent_chat_id "
      "ON received_chat_invites (agent_chat_id)"
    ))


_SCHEMA_MIGRATIONS = (
  # Full IDs are permanent identities, not sequence positions. Append new
  # work in execution order; never renumber a shipped ID to reconcile sources.
  ("0145_goal_room_texts", _add_goal_room_texts),
  ("0146_chat_run_room", _add_chat_run_room),
  ("0147_notification_progress", _add_notification_progress),
  ("0149_live_drawer_work", _index_live_drawer_work),
  ("0145_chat_embed_guest_member", _add_chat_embed_guest_member),
  ("0146_chat_run_started_by_guests", _add_chat_run_started_by_guests),
  ("0148_chat_share_member_pass", _add_chat_share_member_pass),
  ("0148_end_shares_of_left_projects", _end_shares_of_left_projects),
  ("0151_received_chat_last_wrote", _add_received_chat_last_wrote),
  ("0152_received_chat_agent_chat", _add_received_chat_agent_chat),
)


def schema_migration_history(eng) -> list[dict]:
  """Return the durable migration ledger in application order."""
  from sqlalchemy import inspect as sa_inspect, text

  if "schema_migrations" not in sa_inspect(eng).get_table_names():
    return []
  with eng.connect() as conn:
    rows = conn.execute(text(
      "SELECT version, applied_at FROM schema_migrations ORDER BY applied_at, version"
    )).all()
  return [
    {"version": version, "applied_at": applied_at}
    for version, applied_at in rows
  ]


def app_identity_cutover_is_current(eng, data_dir: str) -> bool:
  """Whether database and current-boot filesystem proofs are both current."""
  from sqlalchemy import inspect as sa_inspect, text

  root = Path(data_dir)
  tables = set(sa_inspect(eng).get_table_names())
  if not {"apps", "schema_migrations"}.issubset(tables):
    return False
  file_receipt = root / ".migration-receipts" / "app-identity-files-v1"
  if not file_receipt.is_file():
    return False
  with eng.connect() as conn:
    migrated = conn.execute(text(
      "SELECT 1 FROM schema_migrations WHERE version = :version"
    ), {"version": "0054_retired_app_identities"}).first()
    retired = conn.execute(text(
      "SELECT slug FROM apps WHERE slug IN (:mind, :dreaming)"
    ), {"mind": "mind", "dreaming": "dreaming"}).scalars().all()
  return migrated is not None and not retired


def _ensure_migration_ledger(eng) -> None:
  """Create the durable one-shot ledger if it does not exist yet."""
  from sqlalchemy import text

  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, "
      "applied_at TIMESTAMP NOT NULL"
      ")"
    ))


def _applied_migrations(eng) -> set[str]:
  """Read the completed versions once for one ordered migration pass."""
  from sqlalchemy import text

  with eng.connect() as conn:
    return {
      str(version)
      for (version,) in conn.execute(text(
        "SELECT version FROM schema_migrations"
      ))
    }


def _record_migration(eng, version: str) -> None:
  """Record one completed version after its idempotent body succeeds."""
  from sqlalchemy import text

  with eng.begin() as conn:
    conn.execute(text(
      "INSERT INTO schema_migrations (version, applied_at) "
      "VALUES (:version, :applied_at)"
    ), {
      "version": version,
      "applied_at": datetime.now(UTC).replace(tzinfo=None),
    })


def run_migrations(eng) -> None:
  """Apply pending migrations without replaying recorded completions.

  Boot calls this after ``create_all`` and after the floor check
  (``data_floor``), so the database either holds every floor ID or is new and
  empty. A new one first gets the schema the models do not declare. The IDs of
  the deleted migrations are recorded last, once nothing is missing: until
  then, the next start does it all again (every statement is idempotent). That
  also finishes a first start the floor release began, whose tables still lack
  what the registered migrations add. Those run even when the floor already
  includes them.

  Each migration remains internally idempotent so a crash before its ledger
  insert safely retries it. The ledger row is committed only after the
  migration returns successfully. One runner owns the ledger: it reads the
  applied set once, executes pending entries in registry order, and records
  each success before continuing.
  """
  from sqlalchemy import inspect as sa_inspect

  if "apps" not in sa_inspect(eng).get_table_names():
    return
  _ensure_migration_ledger(eng)
  applied = _applied_migrations(eng)
  registered = {version for version, _migration in _SCHEMA_MIGRATIONS}
  missing = FLOOR_MIGRATIONS - registered - applied
  if missing:
    _prepare_new_database(eng, missing)
  for version, migration in _SCHEMA_MIGRATIONS:
    if version in applied:
      continue
    migration(eng)
    _record_migration(eng, version)
    applied.add(version)
  if missing:
    _record_new_database(eng, missing)


def _prepare_new_database(eng, missing: set[str]) -> None:
  """Give the tables ``create_all`` made their baseline.

  Saved data means a database from before the floor or part of a backup.
  Nothing here can bring it up, so it is refused, not recorded as at the floor
  (boot's floor check normally refuses it first).
  """
  with eng.connect() as conn:
    in_use = holds_saved_data(conn.exec_driver_sql)
  if in_use:
    raise RuntimeError(
      f"data_floor_not_met: this database holds data but lacks "
      f"{len(missing)} of the {FLOOR_VERSION} upgrade steps, first {min(missing)}"
    )
  with eng.begin() as conn:
    install_baseline(conn)


def _record_new_database(eng, missing: set[str]) -> None:
  """Record the deleted migrations of a new database that lacks nothing.

  Columns still missing now are ones only a deleted migration added, to tables
  that a first start of a version older than the floor left behind.
  """
  from sqlalchemy import text

  if gaps := mapped_schema_gaps(eng):
    raise RuntimeError(
      f"database_older_than_floor: this database holds no data but has "
      f"tables from a Möbius older than {FLOOR_VERSION}, which this version "
      f"cannot upgrade (missing {', '.join(gaps[:5])}). Start with an empty "
      "database, or run that version on this one first."
    )
  applied_at = datetime.now(UTC).replace(tzinfo=None)
  with eng.begin() as conn:
    # create_all leaves out the declared indexes of a table that an older
    # version's interrupted first start had already made.
    for table in Base.metadata.sorted_tables:
      for index in table.indexes:
        index.create(conn, checkfirst=True)
    conn.execute(text(
      "INSERT INTO schema_migrations (version, applied_at) "
      "VALUES (:version, :applied_at)"
    ), [{"version": version, "applied_at": applied_at} for version in sorted(missing)])
