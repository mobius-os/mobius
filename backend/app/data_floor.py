"""The upgrade floor: the oldest release whose data this version upgrades.

A database proves it reached the floor release's schema when its migration
ledger holds every ID that release shipped; later IDs, and IDs an install added
locally, do not matter. Anything older is refused before this version writes to
it: the migrations that brought older data up to the floor are deleted
(COMPATIBILITY.md, "Raising the upgrade floor"). The check reads the data only:
Git ancestry and version names say nothing about which migrations a database
actually ran.

Two places run it. Importing ``app.main`` refuses in every process except the
server, because that import is how every updater and image judges new code
(the oldest ones run nothing else). The server itself refuses as the first step
of its lifespan and stays up only to explain. The IDs stay here after their
migrations are deleted, and ledger rows are never removed.

Raising the floor is an edit to the constants below; COMPATIBILITY.md,
"Raising the upgrade floor", says when and what else changes.
"""

import logging
import os
import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from sqlalchemy.engine import make_url

# The floor release and its tag's commit, which the refusal names.
FLOOR_VERSION = "v0.0.4"
FLOOR_COMMIT = "06b09e3746399542dce4f053a63c7a6d81ed3fbb"
# Every ID a database at FLOOR_COMMIT holds: its ``_SCHEMA_MIGRATIONS`` plus any
# earlier floor's IDs. Frozen; a raise only adds (COMPATIBILITY.md).
FLOOR_MIGRATIONS = frozenset({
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
  "0063_chat_run_continuation_control",
  "0063_durable_goal_records",
  "0064_chat_continuity_journal",
  "0064_require_git_app_sources",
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
  "0078_agent_write_journal",
  "0078_browser_access_tables",
  "0079_chat_run_browser_lineage",
  "0080_embed_browser_lineage",
  "0081_browser_account_grants",
  "0081_goal_hold",
  "0082_drop_agent_write_journal",
  "0082_run_owner_input_at",
  "0083_retire_quiet_write_sessions",
  "0083_swap_chat_note_sections",
  "0084_chat_media_directory",
  "0085_app_shell_shortcuts",
  "0086_drop_chat_note_backup",
  "0086_goal_execution_identity",
  "0087_transcript_rows",
  "0088_chat_compaction_drafts",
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
  "0122_chat_run_lifecycle_snapshot_index",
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
  "0135_app_badge_kind",
  "0136_app_runtime_models",
  "0137_bound_remote_project_access",
  "0138_app_source_reviews",
  "0139_retire_saved_copy_sessions",
  "0140_bind_agent_relay_grants_to_invites",
  "0141_credits_stable_installations",
  "0142_project_invite_kind",
  "0142_retire_standing_pull_grants",
  "0143_project_change_authors",
  "0144_chat_room_start",
})


# The only tables a first start fills before its ledger is complete: the ledger,
# the bookkeeping of the search index and of the one v0.0.4 replaced while it
# set up, SQLite's own, and an old migration's marker.
_SETUP_TABLES = re.compile(
  r"schema_migrations|chat_search_(entries_)?fts(_\w+)?|sqlite_\w+|goal_identity_0086_snapshot"
)


def holds_saved_data(execute: Callable[[str], Iterable[Sequence]]) -> bool:
  """Whether any table has a row that setting up a new database did not write."""
  tables = [name for (name,) in execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
  return any(
    row[0]
    for table in tables if not _SETUP_TABLES.fullmatch(table)
    for row in execute(f'SELECT EXISTS (SELECT 1 FROM "{table}")')
  )


@dataclass(frozen=True)
class DataFloorRefusal:
  """Why this version will not start on a database.

  ``reason`` tells data that is too old (``data_floor_not_met``) from a
  database whose age could not be checked (``database_not_checked``).
  ``message`` is one line, so callers can raise it as the last line of an
  error: older updaters keep only the end of one (2000 characters; a restart
  check 1200). The server serves it before sign-in, so it names no file of the
  owner's and no database address.
  """

  reason: str
  message: str


def data_floor_refusal(database_url: str) -> DataFloorRefusal | None:
  """Why this version must not start on the configured database, or None.

  A missing database, or one in which nothing was ever saved
  (``holds_saved_data``), is a new install. That includes a first start cut off
  between creating the tables and recording the migrations. A database in use
  without a ledger is older than the ledger itself, or only part of a backup,
  and is missing every ID.
  """
  url = make_url(database_url)
  if url.get_backend_name() != "sqlite" or url.query.get("uri"):
    return DataFloorRefusal(
      "database_not_checked",
      "This Möbius is set to use a database other than an SQLite file, which "
      "this version cannot check or upgrade, so it will not start. Your data "
      "has not been changed.",
    )
  if not url.database or url.database == ":memory:":
    return None
  # SQLite keeps the log beside the real file, not beside a symlink to it.
  path = Path(os.path.realpath(url.database))
  try:
    if not path.is_file():
      return None
    applied = _ledger_ids(path)
  except (OSError, sqlite3.Error) as exc:
    logging.getLogger(__name__).error("Could not read the database: %s", exc)
    return DataFloorRefusal(
      "database_not_checked",
      "This Möbius could not read its database to check which version wrote "
      "it, so it will not start. Your data has not been changed. "
      f"For support: {type(exc).__name__}, see the server log.",
    )
  if applied is None:
    return None
  missing = sorted(FLOOR_MIGRATIONS - applied)
  if not missing:
    return None
  return DataFloorRefusal(
    "data_floor_not_met",
    f"This Möbius has data from a version older than {FLOOR_VERSION}, which "
    "this version cannot read. Your data has not been changed. To keep using "
    "Möbius, go back to the version you used before this update. "
    f"{FLOOR_VERSION} (commit {FLOOR_COMMIT}) has to run on this data once "
    "before this version can. "
    f"For support: {len(missing)} of the {len(FLOOR_MIGRATIONS)} "
    f"{FLOOR_VERSION} upgrade steps are missing, the first is {missing[0]}.",
  )


def _ledger_ids(path: Path) -> set[str] | None:
  """The ledger's IDs, or None when the database is a new install's.

  Never writes the database or its log, and never checkpoints. Without a log
  every committed row is in the main file, which is opened immutable: no lock,
  no ``-wal`` or ``-shm`` file. A log file means the database is in use or was
  not closed cleanly, so it is read through a read-only connection; SQLite then
  maintains only its shared-memory index, creating ``-shm`` if a crash removed
  it. An immutable read that fails (a writer may have created the log since)
  is tried once more read-only.
  """
  if not os.path.exists(f"{path}-wal"):
    try:
      return _read_ledger(path, "mode=ro&immutable=1")
    except sqlite3.DatabaseError:
      pass
  return _read_ledger(path, "mode=ro")


def _read_ledger(path: Path, mode: str) -> set[str] | None:
  connection = sqlite3.connect(
    f"file:{quote(os.fspath(path))}?{mode}", uri=True, timeout=5,
  )
  try:
    if not holds_saved_data(connection.execute):
      return None
    if not connection.execute(
      "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone():
      return set()
    return {
      version for (version,) in connection.execute(
        "SELECT version FROM schema_migrations"
      )
    }
  finally:
    connection.close()
