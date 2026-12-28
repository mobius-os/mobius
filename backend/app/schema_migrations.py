"""Append-only database upgrades and ORM/live-schema verification.

This module owns every operation that changes or validates schema history.
``database.py`` deliberately owns only engine/session plumbing and ``Base``;
keeping the ledger and its historical functions here makes the append-only end
obvious and prevents current schema work from disappearing into boot plumbing.
"""

import json
import logging
import os
import re
import secrets
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path

from app.config import get_settings
from app.database import Base


def _agent_lifecycle_width_migrations(
  dialect_name: str, columns: list[dict],
) -> list[str]:
  """Return lossless ALTERs for the original undersized activation ids."""
  if dialect_name != "postgresql":
    # SQLite does not enforce VARCHAR lengths and cannot ALTER a column type in
    # place. Its existing 75-character values are already stored losslessly.
    return []
  by_name = {column["name"]: column for column in columns}
  statements = []
  for column_name in ("activation_id", "parent_activation_id"):
    column = by_name.get(column_name)
    length = getattr(column.get("type"), "length", None) if column else None
    if length is not None and length < 75:
      statements.append(
        "ALTER TABLE agent_lifecycle_events "
        f"ALTER COLUMN {column_name} TYPE VARCHAR(75)"
      )
  return statements


def _upgrade_app_capability_contract(value):
  """Advance known contracts and drop retired job-authority fields."""
  if isinstance(value, str):
    try:
      value = json.loads(value)
    except (TypeError, ValueError):
      return None
  if not isinstance(value, dict):
    return None
  schema = value.get("schema")
  if type(schema) is not int or schema not in (1, 2, 3, 4, 5):
    return None

  upgraded = dict(value)
  changed = schema != 5
  background = value.get("background")
  if isinstance(background, dict):
    next_background = {
      key: item for key, item in background.items()
      if key not in ("agent", "authority")
    }
    if next_background != background:
      upgraded["background"] = next_background
      changed = True
  if not isinstance(value.get("public"), dict):
    upgraded["public"] = {"network": []}
    changed = True
  if not changed:
    return None
  upgraded["schema"] = 5
  return upgraded


def _converge_legacy_schema(eng) -> None:
  """Converge every schema that predates the versioned migration ledger.

  Uses SQLAlchemy's database-agnostic inspector so this works for both
  SQLite and PostgreSQL.  Safe to call on every boot — no-ops if already
  up to date. Production creates missing tables before calling this function,
  which lets migrations move legacy column data into newly introduced tables.
  Direct callers with no application tables still no-op.
  """
  from sqlalchemy import JSON as SAJSON, bindparam, inspect as sa_inspect, text
  inspector = sa_inspect(eng)
  tables = inspector.get_table_names()
  if "apps" not in tables:
    return  # fresh install — create_all handles it
  # Removed built-in image generation left two provider-specific columns on
  # existing installs. Drop them instead of carrying dead schema forever;
  # fresh installs never create them because the ORM no longer declares them.
  if "owner" in tables:
    owner_cols = {c["name"] for c in inspector.get_columns("owner")}
    if "gemini_api_key_enc" in owner_cols:
      with eng.connect() as conn:
        conn.execute(text(
          "ALTER TABLE owner DROP COLUMN gemini_api_key_enc"
        ))
        conn.commit()
  if "chats" in tables:
    chats_cols = {c["name"] for c in inspector.get_columns("chats")}
    if "generated_images" in chats_cols:
      with eng.connect() as conn:
        conn.execute(text(
          "ALTER TABLE chats DROP COLUMN generated_images"
        ))
        conn.commit()
  # Retire the pre-ChatRun per-chat marker without losing an interrupted turn
  # across the upgrade. ``main._init_db`` creates ``chat_runs`` first, then this
  # migration copies every still-running legacy marker that lacks a durable run
  # identity. Only after the recovery handle exists do we drop both old
  # columns. Each insert is independently idempotent by the NOT EXISTS query,
  # and each DROP is independently schema-gated for crash-safe retries.
  if "chats" in tables and "chat_runs" in tables:
    chats_cols = {c["name"] for c in inspector.get_columns("chats")}
    if "run_status" in chats_cols:
      provider_expr = "c.provider" if "provider" in chats_cols else "NULL"
      started_expr = (
        "c.run_started_at" if "run_started_at" in chats_cols else "NULL"
      )
      with eng.connect() as conn:
        legacy = conn.execute(text(
          f"SELECT c.id, {provider_expr}, {started_expr} "
          "FROM chats c "
          "WHERE c.run_status = 'running' "
          "AND NOT EXISTS ("
          "SELECT 1 FROM chat_runs r "
          "WHERE r.chat_id = c.id AND r.status = 'running'"
          ")"
        )).all()
        insert_run = text(
          "INSERT INTO chat_runs "
          "(id, chat_id, status, provider, started_at) "
          "VALUES (:id, :chat_id, 'running', :provider, :started_at)"
        )
        now = datetime.now(UTC).replace(tzinfo=None)
        for chat_id, provider, started_at in legacy:
          conn.execute(insert_run, {
            "id": str(uuid.uuid4()),
            "chat_id": chat_id,
            "provider": provider,
            "started_at": started_at or now,
          })
        conn.commit()
      with eng.connect() as conn:
        conn.execute(text("ALTER TABLE chats DROP COLUMN run_status"))
        conn.commit()
      chats_cols.remove("run_status")
    if "run_started_at" in chats_cols:
      with eng.connect() as conn:
        conn.execute(text("ALTER TABLE chats DROP COLUMN run_started_at"))
        conn.commit()
  apps_cols = {c["name"] for c in inspector.get_columns("apps")}
  if "chats" in tables:
    chats_cols = {c["name"] for c in inspector.get_columns("chats")}
    if "title_locked" not in chats_cols:
      with eng.connect() as conn:
        conn.execute(text(
          "ALTER TABLE chats ADD COLUMN title_locked BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        conn.commit()
    if "live_assistant" not in chats_cols:
      with eng.connect() as conn:
        conn.execute(text(
          "ALTER TABLE chats ADD COLUMN live_assistant JSON NULL"
        ))
        conn.commit()
  if "chat_id" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN chat_id VARCHAR(64) NULL"))
      conn.commit()
  if "source_dir" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN source_dir VARCHAR(512) NULL"))
      conn.commit()
  if "pinned_at" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN pinned_at DATETIME NULL"))
      conn.commit()
  if "share_with_apps" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN share_with_apps VARCHAR(16) "
        "NOT NULL DEFAULT 'none'"
      ))
      conn.commit()
  if "cross_app_access" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN cross_app_access VARCHAR(16) "
        "NOT NULL DEFAULT 'none'"
      ))
      conn.commit()
  if "offline_capable" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN offline_capable BOOLEAN "
        "NOT NULL DEFAULT FALSE"
      ))
      conn.commit()
  if "manage_apps" not in apps_cols:
    # Install authority — distinct from cross_app_access (storage).
    # Defaults to 0; apps gain authority by declaring
    # permissions.manage_apps=true in their manifest and reinstalling.
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN manage_apps BOOLEAN "
        "NOT NULL DEFAULT FALSE"
      ))
      conn.commit()
  if "manage_skills" not in apps_cols:
    # Skills-management authority — gates the /api/skills install/uninstall
    # surface. Defaults to 0; apps gain it by declaring
    # permissions.manage_skills=true in their manifest and reinstalling.
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN manage_skills BOOLEAN "
        "NOT NULL DEFAULT FALSE"
      ))
      conn.commit()
  if "github_access" not in apps_cols:
    # GitHub data access — gates the read-only proxy and reviewed contribution
    # submit surface. Connection management has its own stronger grant below.
    # apps gain it by declaring permissions.github_access=true in their
    # manifest and reinstalling.
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN github_access BOOLEAN "
        "NOT NULL DEFAULT FALSE"
      ))
      conn.commit()
  if "github_connect" not in apps_cols:
    # GitHub credential-management authority: device flow, PAT install, status,
    # and disconnect. Kept separate so a future read-only GitHub consumer never
    # inherits account mutation merely to inspect public repository state.
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN github_connect BOOLEAN "
        "NOT NULL DEFAULT FALSE"
      ))
      conn.commit()
  if "filesystem_access" not in apps_cols:
    # Privileged owner-filesystem capability for the Editor. Existing apps stay
    # denied until reinstalled from a manifest that explicitly requests it.
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN filesystem_access BOOLEAN "
        "NOT NULL DEFAULT FALSE"
      ))
      conn.commit()
  if "manifest_url" not in apps_cols:
    # Install identity — see models.App.manifest_url. Nullable for
    # user-built apps; installed apps stamp it on install/update.
    with eng.connect() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN manifest_url VARCHAR(1024) NULL"))
      conn.commit()
  with eng.connect() as conn:
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_apps_manifest_url ON apps (manifest_url)"
    ))
    conn.commit()
  if "share_manifest_url" not in apps_cols:
    # Optional distribution metadata for locally-built apps. This is not
    # install identity: attaching a public manifest must never make the local
    # source tree Store-managed or change update matching.
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN share_manifest_url VARCHAR(1024) NULL"
      ))
      conn.commit()
  if "version" not in apps_cols:
    # Installed manifest version — see models.App.version. Nullable;
    # existing rows backfill on their next install/update.
    with eng.connect() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN version VARCHAR(32) NULL"))
      conn.commit()
  if "embeds_agent" not in apps_cols:
    # The app mounts an embedded agent chat — see models.App.embeds_agent.
    # Existing rows default false; backfill on their next install/update.
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN embeds_agent BOOLEAN NOT NULL DEFAULT FALSE"
      ))
      conn.commit()
  if "deleted_at" not in apps_cols:
    # Reversible-uninstall tombstone — see models.App.deleted_at (feature 110).
    # Additive + nullable: every existing row reads deleted_at IS NULL = live,
    # so behavior is byte-identical until an app is actually soft-deleted.
    with eng.connect() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN deleted_at DATETIME NULL"))
      conn.commit()
  if "theme_color" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN theme_color VARCHAR(16) NULL"))
      conn.commit()
  if "background_color" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN background_color VARCHAR(16) NULL"))
      conn.commit()
  if "display" not in apps_cols:
    # Per-app PWA display mode (web-manifest `display`); see models.App.display.
    # Additive + nullable: every existing row reads display IS NULL, which the
    # manifest serves as "standalone" — byte-identical to prior behavior.
    with eng.connect() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN display VARCHAR(16) NULL"))
      conn.commit()
  # Slug column: split into three independent idempotent gates so a
  # crash anywhere in the sequence leaves a recoverable state. The
  # previous shape gated the backfill on "column missing", which
  # meant a mid-loop crash would commit the ALTER but skip the
  # backfill+index on every subsequent boot — leaving NULL slugs
  # forever and silently degrading the three-dots menu on every
  # legacy app. Each gate below re-checks its own precondition.
  if "slug" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN slug VARCHAR(128) NULL"
      ))
      conn.commit()
  # Backfill: runs whenever any row has a NULL slug. Idempotent —
  # already-populated rows are filtered out by the WHERE clause and
  # their slugs are read into `taken` so we don't collide with them.
  #
  # The app_identity slug algorithm is intentionally inlined here. Importing
  # application lifecycle code into the frozen baseline migration would let a
  # later app edit prevent the database from booting. The implementation is
  # frozen to this copy; if the live algorithm changes, decide explicitly
  # whether old rows should retain their historical identity.
  def _slugify_for_source_dir(name: str) -> str:
    slug = "".join(
      ch if ch.isalnum() else "-" for ch in (name or "").lower()
    ).strip("-")
    while "--" in slug:
      slug = slug.replace("--", "-")
    slug = slug or "app"
    if slug.isdigit():
      slug = f"app-{slug}"
    return slug

  with eng.connect() as conn:
    null_rows = conn.execute(
      text("SELECT id, name FROM apps WHERE slug IS NULL ORDER BY id")
    ).fetchall()
    if null_rows:
      existing = conn.execute(
        text("SELECT slug FROM apps WHERE slug IS NOT NULL")
      ).fetchall()
      taken: set[str] = {r[0] for r in existing if r[0]}
      for row in null_rows:
        base = _slugify_for_source_dir(row[1])
        candidate = base
        suffix = 2
        while candidate in taken:
          candidate = f"{base}-{suffix}"
          suffix += 1
        taken.add(candidate)
        conn.execute(
          text("UPDATE apps SET slug = :s WHERE id = :i"),
          {"s": candidate, "i": row[0]},
        )
      conn.commit()
  # Unique index: separate gate so a crashed backfill on a prior boot
  # doesn't leave us indexless forever. `IF NOT EXISTS` handles the
  # happy-path re-run case at zero cost.
  with eng.connect() as conn:
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS ix_apps_slug ON apps (slug)"
    ))
    conn.commit()
  if "icon_png" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN icon_png BLOB NULL"))
      conn.commit()
  if "icon_override_png" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN icon_override_png BLOB NULL"
      ))
      conn.commit()
  if "icon_ownership_split" not in apps_cols:
    # Existing icon_png values predate package/override separation and must be
    # classified from accepted source before either writer may replace them.
    # New ORM-created rows explicitly write TRUE; a raw or interrupted insert
    # remains safely eligible for startup reconciliation.
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN icon_ownership_split "
        "BOOLEAN NOT NULL DEFAULT FALSE"
      ))
      conn.commit()
  # Per-app token nonce. Add the column, then backfill
  # any NULL row with a fresh random nonce so existing apps get the same
  # id-reuse protection as new ones. Two independent idempotent gates so a
  # crash between them still converges on the next boot.
  if "token_nonce" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN token_nonce VARCHAR(32) NULL"
      ))
      conn.commit()
  import secrets
  with eng.connect() as conn:
    null_nonce = conn.execute(
      text("SELECT id FROM apps WHERE token_nonce IS NULL")
    ).fetchall()
    for row in null_nonce:
      conn.execute(
        text("UPDATE apps SET token_nonce = :n WHERE id = :i"),
        {"n": secrets.token_hex(16), "i": row[0]},
      )
    if null_nonce:
      conn.commit()
  if "chat_log_access" not in apps_cols:
    # Chat-log read tier gating GET /api/chat-logs.
    # Defaults to 'none'; an app gains read access by declaring
    # permissions.chat_log_access in its manifest (validated in
    # install.py) and the owner consenting at install. See models.App.
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN chat_log_access VARCHAR(16) "
        "NOT NULL DEFAULT 'none'"
      ))
      conn.commit()
  else:
    # `full` was a legacy spelling for the same structurally redacted active
    # chat view as `summary`; it never exposed raw transcripts. Move existing
    # grants forward deliberately before the stricter schema/ladders load.
    with eng.connect() as conn:
      conn.execute(text(
        "UPDATE apps SET chat_log_access = 'summary' "
        "WHERE chat_log_access = 'full'"
      ))
      conn.commit()
  # Per-app git model (feature 084). Both columns are nullable with no
  # backfill: NULL means "no upstream recorded," which is correct for
  # every app installed before the flag was turned on. See models.App.
  if "upstream_commit" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN upstream_commit VARCHAR(64) NULL"
      ))
      conn.commit()
  if "source_commit" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN source_commit VARCHAR(64) NULL"
      ))
      conn.commit()
  if "conflict_resolver_chat_id" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN conflict_resolver_chat_id "
        "VARCHAR(64) NULL"
      ))
      conn.commit()
  if "conflict_resolver_upstream_commit" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN conflict_resolver_upstream_commit "
        "VARCHAR(64) NULL"
      ))
      conn.commit()
  if "upstream_jsx_sha" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN upstream_jsx_sha VARCHAR(64) NULL"
      ))
      conn.commit()
  if "offline_contract" not in apps_cols:
    # Offline contract from the manifest `offline` block (P1-D). Nullable JSON;
    # NULL for apps with no block or apps installed before this migration. The
    # column is informational — no existing query filters on it (that is an
    # explicit design decision: the offline_capable bool flag is the runtime
    # gate; this stores the rich declaration for the agent + future UI).
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN offline_contract JSON NULL"
      ))
      conn.commit()
  if "system_prompt_file" not in apps_cols:
    # Installed system-app prompt contribution. Existing apps remain inert
    # until updated from a manifest that explicitly declares the file.
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN system_prompt_file VARCHAR(255) NULL"
      ))
      conn.commit()
  if "system_app" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN system_app BOOLEAN "
        "NOT NULL DEFAULT 0"
      ))
      # The system-prompt mechanism predates the explicit identity by one
      # release. Preserve those already-reviewed live capabilities.
      conn.execute(text(
        "UPDATE apps SET system_app = 1 "
        "WHERE system_prompt_file IS NOT NULL"
      ))
      conn.commit()
  if "capability_contract" not in apps_cols:
    with eng.connect() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN capability_contract JSON NULL"
      ))
      conn.commit()
  # Authority used to be an execution-policy switch in capability receipts.
  # Server-side jobs now have one owner-trusted process path, so rewrite known
  # historical receipts once rather than leaving inert policy vocabulary in
  # owner-visible app reviews forever. Unknown future schemas remain untouched.
  with eng.connect() as conn:
    rows = conn.execute(text(
      "SELECT id, capability_contract FROM apps "
      "WHERE capability_contract IS NOT NULL"
    )).fetchall()
    update_contract = text(
      "UPDATE apps SET capability_contract = :contract WHERE id = :app_id"
    ).bindparams(bindparam("contract", type_=SAJSON))
    changed_contracts = 0
    for app_id, contract in rows:
      upgraded = _upgrade_app_capability_contract(contract)
      if upgraded is None:
        continue
      conn.execute(update_contract, {"contract": upgraded, "app_id": app_id})
      changed_contracts += 1
    if changed_contracts:
      conn.commit()
  if "chats" in tables:
    chats_cols = {c["name"] for c in inspector.get_columns("chats")}
    _add = []
    if "uploads" not in chats_cols:
      _add.append("ALTER TABLE chats ADD COLUMN uploads JSON NOT NULL DEFAULT '[]'")
    if "pending_messages" not in chats_cols:
      _add.append(
        "ALTER TABLE chats ADD COLUMN pending_messages JSON NOT NULL DEFAULT '[]'"
      )
    if "deleted_at" not in chats_cols:
      _add.append("ALTER TABLE chats ADD COLUMN deleted_at DATETIME")
    if "session_id" not in chats_cols:
      _add.append("ALTER TABLE chats ADD COLUMN session_id VARCHAR(128)")
    if "provider" not in chats_cols:
      _add.append(
        "ALTER TABLE chats ADD COLUMN provider VARCHAR(32) "
        "NOT NULL DEFAULT 'claude'"
      )
    if "agent_settings_json" not in chats_cols:
      # Nullable JSON blob holding per-chat overrides for the agent
      # runtime (model, effort, ...). Null means "fall back to the
      # global default in /data/shared/agent-settings.json".
      _add.append(
        "ALTER TABLE chats ADD COLUMN agent_settings_json JSON"
      )
    if "system_prompt_snapshot_id" not in chats_cols:
      # Existing and empty chats start NULL. The first turn after this
      # migration captures one immutable, content-addressed prompt snapshot;
      # later app installs/updates/uninstalls cannot change that chat's prompt.
      _add.append(
        "ALTER TABLE chats ADD COLUMN system_prompt_snapshot_id VARCHAR(64) NULL"
      )
    if "auto_resume_on_limit" not in chats_cols:
      # Paid provider-limit retries start off until the owner enables them.
      _add.append(
        "ALTER TABLE chats ADD COLUMN auto_resume_on_limit BOOLEAN "
        "NOT NULL DEFAULT FALSE"
      )
    if "auto_resume_on_restart" not in chats_cols:
      # Möbius-initiated planned restarts continue by default.
      _add.append(
        "ALTER TABLE chats ADD COLUMN auto_resume_on_restart BOOLEAN "
        "NOT NULL DEFAULT TRUE"
      )
    if "pinned_at" not in chats_cols:
      # NOT NULL = pinned. Drawer sort key (see routes/chats.py).
      _add.append("ALTER TABLE chats ADD COLUMN pinned_at DATETIME NULL")
    if "created_by_app_id" not in chats_cols:
      # App that opened this chat via the app-attributed chat contract
      # (design §1). NULL = an ordinary owner chat. No FK constraint in
      # the ALTER — SQLite can't add one post-hoc, and the column is an
      # attribution tag, not a referential-integrity guarantee (a
      # deleted app leaving a stale id behind just reads as "no live
      # owner app," which the route tolerates). See models.Chat.
      _add.append("ALTER TABLE chats ADD COLUMN created_by_app_id INTEGER NULL")
    if "activity_at" not in chats_cols:
      # Drawer ordering key that advances only on owner-send. Backfill
      # existing rows to updated_at so their current order is preserved
      # the first time this column appears. See models.Chat.activity_at.
      _add.append("ALTER TABLE chats ADD COLUMN activity_at DATETIME NULL")
      _add.append(
        "UPDATE chats SET activity_at = updated_at WHERE activity_at IS NULL"
      )
    if _add:
      with eng.connect() as conn:
        for stmt in _add:
          conn.execute(text(stmt))
        conn.commit()

  if "owner" in tables:
    owner_cols = {c["name"] for c in inspector.get_columns("owner")}
    _add_owner = []
    if "provider" not in owner_cols:
      _add_owner.append(
        "ALTER TABLE owner ADD COLUMN provider VARCHAR(32) "
        "NOT NULL DEFAULT 'claude'"
      )
    if "auto_resume_on_limit_default" not in owner_cols:
      # Paid provider-limit retries start off. Later chat selections update this
      # owner seed so new chats inherit the most recently chosen value.
      _add_owner.append(
        "ALTER TABLE owner ADD COLUMN auto_resume_on_limit_default BOOLEAN "
        "NOT NULL DEFAULT FALSE"
      )
    if "auto_resume_on_restart_default" not in owner_cols:
      _add_owner.append(
        "ALTER TABLE owner ADD COLUMN auto_resume_on_restart_default BOOLEAN "
        "NOT NULL DEFAULT TRUE"
      )
    if "model_prefs_json" not in owner_cols:
      # Nullable JSON blob holding the owner's model-picker
      # preferences (e.g. hidden model IDs). Null = "show
      # everything" — no backfill needed; the picker treats
      # absence as the default state. See models.Owner for the
      # schema.
      _add_owner.append(
        "ALTER TABLE owner ADD COLUMN model_prefs_json JSON"
      )
    if "walkthrough_completed_at" not in owner_cols:
      # NULL = "show the walkthrough." No backfill: existing owners
      # of this single-owner-per-install platform will see the
      # walkthrough exactly once on their next sign-in, which is
      # the explicitly chosen rollout for the new onboarding.
      _add_owner.append(
        "ALTER TABLE owner ADD COLUMN walkthrough_completed_at DATETIME"
      )
    if "token_epoch" not in owner_cols:
      # JWT-revocation generation counter. DEFAULT 0 means existing
      # owners migrate to epoch 0 and their already-issued tokens
      # (which carry no epoch claim) keep validating as epoch 0 — no
      # forced sign-out on upgrade. The owner bumps it to 1+ via "sign
      # out everywhere", which strands every pre-bump token. See
      # models.Owner.token_epoch.
      _add_owner.append(
        "ALTER TABLE owner ADD COLUMN token_epoch INTEGER NOT NULL DEFAULT 0"
      )
    if "sso_subject" not in owner_cols:
      _add_owner.append(
        "ALTER TABLE owner ADD COLUMN sso_subject VARCHAR(128)"
      )
    if "sso_email" not in owner_cols:
      _add_owner.append(
        "ALTER TABLE owner ADD COLUMN sso_email VARCHAR(320)"
      )
    if _add_owner:
      with eng.connect() as conn:
        for stmt in _add_owner:
          conn.execute(text(stmt))
        conn.commit()

  # `chat_runs` is a newer table (persistence redesign Step 3): create_all
  # builds it fresh with the current schema, but on an already-deployed DB the
  # table exists WITHOUT the provider-park columns, so add them here. Guarded on
  # the table existing — a fresh install returned above (create_all handles it).
  if "chat_runs" in tables:
    chat_runs_cols = {c["name"] for c in inspector.get_columns("chat_runs")}
    _add_runs = []
    if "parked_until" not in chat_runs_cols:
      _add_runs.append(
        "ALTER TABLE chat_runs ADD COLUMN parked_until DATETIME NULL"
      )
    if "park_reason" not in chat_runs_cols:
      _add_runs.append(
        "ALTER TABLE chat_runs ADD COLUMN park_reason VARCHAR(32) NULL"
      )
    if "restart_nonce" not in chat_runs_cols:
      _add_runs.append(
        "ALTER TABLE chat_runs ADD COLUMN restart_nonce VARCHAR(128) NULL"
      )
    if "provider_session_id" not in chat_runs_cols:
      _add_runs.append(
        "ALTER TABLE chat_runs ADD COLUMN provider_session_id "
        "VARCHAR(128) NULL"
      )
    for column in (
      "input_tokens",
      "output_tokens",
      "cache_read_input_tokens",
      "cache_creation_input_tokens",
      "reasoning_output_tokens",
      "total_tokens",
      "model_context_window",
    ):
      if column not in chat_runs_cols:
        _add_runs.append(
          f"ALTER TABLE chat_runs ADD COLUMN {column} INTEGER NULL"
        )
    if "usage_json" not in chat_runs_cols:
      _add_runs.append(
        "ALTER TABLE chat_runs ADD COLUMN usage_json JSON NULL"
      )
    if _add_runs:
      with eng.connect() as conn:
        for stmt in _add_runs:
          conn.execute(text(stmt))
        conn.commit()

  # d6fae591 briefly copied Codex delegated prompts/thread previews into
  # non-terminal lifecycle ``summary``. Remove all such already-persisted
  # values on upgrade. The corrected emitter keeps identity/role on agent_type
  # and reserves Codex summary for terminal provider-authored results, so this
  # structural cleanup needs no brittle inference from clipped source ids.
  if "agent_lifecycle_events" in tables:
    with eng.connect() as conn:
      conn.execute(text(
        "UPDATE agent_lifecycle_events SET summary = NULL "
        "WHERE provider = 'codex' AND summary IS NOT NULL "
        "AND event_type IN ('agent_spawned', 'agent_started')"
      ))
      conn.commit()

  # The same commit introduced activation ids as ``activation-`` + SHA-256 (75
  # characters) but declared both columns VARCHAR(70). SQLite ignores the
  # declared VARCHAR length, so its already-deployed rows are intact and need no
  # table rebuild. PostgreSQL enforces it and therefore needs an explicit widen:
  # create_all never alters an existing table. Widening is lossless and each
  # column is independently gated so a restart after one ALTER converges.
  if (
    eng.dialect.name == "postgresql"
    and "agent_lifecycle_events" in tables
  ):
    _widen_lifecycle = _agent_lifecycle_width_migrations(
      eng.dialect.name,
      inspector.get_columns("agent_lifecycle_events"),
    )
    if _widen_lifecycle:
      with eng.connect() as conn:
        for stmt in _widen_lifecycle:
          conn.execute(text(stmt))
        conn.commit()

  # Unread tracking for the in-app notification preview. Backfill pre-feature
  # history as read in the SAME transaction as the ALTER — an upgrade must not
  # greet the owner with a badge counting every notification ever sent, and a
  # crash between the two statements must not leave that state half-applied.
  if "notifications" in tables:
    notif_cols = {c["name"] for c in inspector.get_columns("notifications")}
    if "read_at" not in notif_cols:
      with eng.connect() as conn:
        conn.execute(text(
          "ALTER TABLE notifications ADD COLUMN read_at DATETIME NULL"
        ))
        conn.execute(text(
          "UPDATE notifications SET read_at = sent_at WHERE read_at IS NULL"
        ))
        conn.commit()


def _add_chat_run_goal_objective(eng) -> None:
  """Persist active goal identity on its owning durable run.

  The bounded backfill covers a goal already running during this upgrade. User
  timestamps are server-authored, and the run starts after its initiating row
  is committed; later steered questions therefore fall strictly after the run
  boundary and cannot replace the initiating ``/goal`` candidate.
  """
  import re
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if "chat_runs" not in tables:
    return
  columns = {column["name"] for column in inspector.get_columns("chat_runs")}
  if "goal_objective" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE chat_runs ADD COLUMN goal_objective TEXT NULL"
    ))
    rows = (
      conn.execute(text(
        "SELECT r.id, r.started_at, c.messages "
        "FROM chat_runs r JOIN chats c ON c.id = r.chat_id "
        "WHERE r.status IN ('running', 'parked', 'resume_pending')"
      )).all()
      if "chats" in tables
      else []
    )
    for run_id, raw_started_at, raw_messages in rows:
      try:
        started_at = raw_started_at
        if isinstance(started_at, str):
          started_at = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        if started_at.tzinfo is None:
          started_at = started_at.replace(tzinfo=UTC)
        started_ms = started_at.timestamp() * 1000
        messages = (
          json.loads(raw_messages)
          if isinstance(raw_messages, str)
          else list(raw_messages or [])
        )
      except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
        continue
      initiating = None
      for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
          continue
        timestamp = message.get("ts")
        if isinstance(timestamp, (int, float)) and timestamp <= started_ms:
          initiating = message
      content = initiating.get("content", "") if initiating else ""
      if not isinstance(content, str):
        continue
      match = re.match(r"^\s*/goal(?:\s+([\s\S]+))?\s*$", content)
      objective = (match.group(1) or "").strip() if match else ""
      if not objective or objective.lower() == "clear":
        continue
      conn.execute(text(
        "UPDATE chat_runs SET goal_objective = :objective WHERE id = :run_id"
      ), {"objective": objective, "run_id": run_id})


def _add_chat_run_goal_plan(eng) -> None:
  """Add the bounded plan snapshot and optimistic revision to goal roots."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chat_runs")}
  with eng.begin() as conn:
    if "goal_plan_json" not in columns:
      conn.execute(text(
        "ALTER TABLE chat_runs ADD COLUMN goal_plan_json JSON NULL"
      ))
    if "goal_plan_revision" not in columns:
      conn.execute(text(
        "ALTER TABLE chat_runs ADD COLUMN goal_plan_revision INTEGER "
        "NOT NULL DEFAULT 0"
      ))


def _add_chat_run_goal_identity(eng) -> None:
  """Give a native Goal identity that survives logical-run recovery."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chat_runs")}
  with eng.begin() as conn:
    if "goal_id" not in columns:
      conn.execute(text("ALTER TABLE chat_runs ADD COLUMN goal_id VARCHAR(64) NULL"))
    required = {"id", "root_run_id", "goal_objective"}
    if not required.issubset(columns):
      return
    rows = conn.execute(text(
      "SELECT id, root_run_id FROM chat_runs "
      "WHERE goal_objective IS NOT NULL"
    )).mappings().all()
    for row in rows:
      # Historical logical roots are the only identity the old schema proves.
      # Never merge two Goals merely because their objective text matches: an
      # owner may deliberately start the same Goal again. Future recovery rows
      # inherit the stable id through goal_identity_for_run_start.
      identity = str(row["root_run_id"] or row["id"])
      conn.execute(text(
        "UPDATE chat_runs SET goal_id = :goal_id WHERE id = :run_id "
        "AND goal_id IS NULL"
      ), {"goal_id": identity, "run_id": row["id"]})
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_chat_runs_goal_id ON chat_runs (goal_id)"
    ))


def _add_chat_run_root_identity(eng) -> None:
  """Give every physical run a stable logical identity across continuations."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chat_runs")}
  with eng.begin() as conn:
    if "root_run_id" not in columns:
      conn.execute(text(
        "ALTER TABLE chat_runs ADD COLUMN root_run_id VARCHAR(64) NULL"
      ))
    # Idempotent backfill: pre-feature physical runs are each their own logical
    # root. New continuation writes inherit explicitly in chat_writer.
    conn.execute(text(
      "UPDATE chat_runs SET root_run_id = id WHERE root_run_id IS NULL"
    ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_chat_runs_root_run_id "
      "ON chat_runs (root_run_id)"
    ))
    if eng.dialect.name == "postgresql":
      conn.execute(text(
        "ALTER TABLE chat_runs ALTER COLUMN root_run_id SET NOT NULL"
      ))


def _require_app_identity(eng) -> None:
  """Make every app row retain its canonical URL and source identities.

  Fresh databases receive ordinary NOT NULL + CHECK constraints from the ORM
  model. SQLite cannot add those constraints to an existing table without a
  high-risk table rebuild, so upgraded databases enforce the identical write
  boundary with small BEFORE triggers after proving every stored row is ready.
  PostgreSQL can promote the columns directly.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "apps" not in inspector.get_table_names():
    return
  app_columns = {column["name"] for column in inspector.get_columns("apps")}
  with eng.begin() as conn:
    # Frozen migration copy. Historical identities must not change when the
    # lifecycle helper evolves after this migration has shipped.
    def slugify_for_source_dir(name: str) -> str:
      slug = "".join(
        ch if ch.isalnum() else "-" for ch in (name or "").lower()
      ).strip("-")
      while "--" in slug:
        slug = slug.replace("--", "-")
      slug = slug or "app"
      if slug.isdigit():
        slug = f"app-{slug}"
      return slug

    apps_root = Path(get_settings().data_dir) / "apps"
    used_slugs = {
      str(slug)
      for (slug,) in conn.execute(text(
        "SELECT slug FROM apps "
        "WHERE slug IS NOT NULL AND length(trim(slug)) > 0"
      ))
    }
    missing_slugs = conn.execute(text(
      "SELECT id, name FROM apps "
      "WHERE slug IS NULL OR length(trim(slug)) = 0 ORDER BY id"
    )).all()
    for app_id, name in missing_slugs:
      base = slugify_for_source_dir(str(name or ""))
      slug = base
      suffix = 2
      while slug in used_slugs:
        slug = f"{base}-{suffix}"
        suffix += 1
      conn.execute(text(
        "UPDATE apps SET slug = :slug WHERE id = :app_id"
      ), {"slug": slug, "app_id": app_id})
      used_slugs.add(slug)
    source_projection = "jsx_source" if "jsx_source" in app_columns else "NULL"
    apps_root_resolved = apps_root.resolve()
    existing_sources = conn.execute(text(
      "SELECT id, source_dir FROM apps "
      "WHERE source_dir IS NOT NULL AND length(trim(source_dir)) > 0 "
      "ORDER BY id"
    )).all()
    canonical_sources: dict[str, int] = {}
    canonical_updates: list[tuple[int, str]] = []
    for app_id, stored_source in existing_sources:
      try:
        resolved_path = Path(stored_source).resolve()
      except (OSError, RuntimeError) as exc:
        raise RuntimeError(
          f"cannot require app identity: app {app_id} has an invalid source_dir"
        ) from exc
      if (
        resolved_path.parent != apps_root_resolved
        or resolved_path.name.isdigit()
      ):
        raise RuntimeError(
          "cannot require app identity: app "
          f"{app_id} source_dir is outside the canonical apps root"
        )
      resolved = str(resolved_path)
      prior_owner = canonical_sources.get(resolved)
      if prior_owner is not None:
        raise RuntimeError(
          "cannot require app identity: apps "
          f"{prior_owner} and {app_id} resolve to the same source_dir"
        )
      canonical_sources[resolved] = app_id
      if str(stored_source) != resolved:
        canonical_updates.append((app_id, resolved))
    for app_id, resolved in canonical_updates:
      conn.execute(text(
        "UPDATE apps SET source_dir = :source_dir WHERE id = :app_id"
      ), {"source_dir": resolved, "app_id": app_id})
    reserved_sources = set(canonical_sources)
    missing_sources = conn.execute(text(
      f"SELECT id, slug, {source_projection} AS jsx_source FROM apps "
      "WHERE source_dir IS NULL OR length(trim(source_dir)) = 0"
    )).all()
    for app_id, slug, jsx_source in missing_sources:
      if not slug or not str(slug).strip():
        raise RuntimeError(
          f"cannot require app identity: app {app_id} has no slug"
        )
      # URL slugs on very old/corrupt rows were never a filesystem trust
      # boundary. Preserve the URL identity in SQLite, but derive the source
      # basename through the same sanitizer used for newly allocated apps.
      source_basename = slugify_for_source_dir(str(slug))
      source_dir = apps_root / source_basename
      app_git = None
      if isinstance(jsx_source, str):
        from app import app_git

        def reusable_legacy_tree(path: Path) -> bool:
          marker = path / ".mobius-identity-migration"
          try:
            migration_owned = marker.read_text(encoding="utf-8") == (
              f"0004_app_identity_required:{app_id}\n"
            )
          except (FileNotFoundError, OSError):
            migration_owned = False
          try:
            names = {child.name for child in path.iterdir()}
          except (FileNotFoundError, OSError):
            names = set()
          # A crash before the atomic marker publish can leave only the new
          # directory (or its marker temp); a crash in the older implementation
          # could leave only ensure_repo's clean seed. Neither contains owner
          # source, so this app may safely resume the same deterministic path.
          if names <= {
            ".git",
            ".gitignore",
            ".mobius-identity-migration",
            ".mobius-identity-migration.tmp",
          }:
            return True
          try:
            same_entry = (path / "index.jsx").read_text(
              encoding="utf-8"
            ) == jsx_source
          except (FileNotFoundError, OSError):
            return False
          if not same_entry:
            return False
          # A valid marker plus the stored source is exactly the partial state
          # this migration itself can leave between write and commit. Without
          # the marker, accept only an already-clean equivalent repository.
          return migration_owned or (
            app_git.is_repo(path) and not app_git.worktree_dirty(path)
          )

      # Allocate every missing identity, even when an extremely old schema has
      # no stored JSX. Reservations cover existing rows and earlier assignments
      # in this transaction. Resolved containment rejects symlinks that escape
      # apps_root before any mkdir, marker, or Git operation can touch them.
      candidate_number = 0
      while True:
        if candidate_number == 0:
          candidate = source_dir
        elif candidate_number == 1:
          candidate = apps_root / f"{source_basename}-legacy-{app_id}"
        else:
          candidate = apps_root / (
            f"{source_basename}-legacy-{app_id}-{candidate_number}"
          )
        candidate_number += 1
        try:
          resolved_path = candidate.resolve()
        except (OSError, RuntimeError):
          # A pathological occupied basename (for example a symlink loop) does
          # not get to brick boot; allocate the next deterministic sibling.
          continue
        resolved = str(resolved_path)
        if (
          resolved_path.parent != apps_root_resolved
          or resolved_path.name.isdigit()
          or resolved in reserved_sources
        ):
          continue
        if candidate.exists():
          if app_git is None or not reusable_legacy_tree(candidate):
            continue
        source_dir = candidate
        reserved_sources.add(resolved)
        break

      if isinstance(jsx_source, str):
        source_dir.mkdir(parents=True, exist_ok=True)
        marker = source_dir / ".mobius-identity-migration"
        marker_temp = source_dir / ".mobius-identity-migration.tmp"
        marker_temp.write_text(
          f"0004_app_identity_required:{app_id}\n", encoding="utf-8"
        )
        os.replace(marker_temp, marker)
        try:
          app_git.ensure_repo(source_dir)
          # Keep the durable ownership marker through the source commit without
          # accepting it as app source. A crash at any earlier boundary can now
          # retry the same directory deterministically.
          exclude = source_dir / ".git" / "info" / "exclude"
          exclude.parent.mkdir(parents=True, exist_ok=True)
          existing_exclude = (
            exclude.read_text(encoding="utf-8")
            if exclude.exists()
            else ""
          )
          if ".mobius-identity-migration" not in existing_exclude.splitlines():
            exclude.write_text(
              existing_exclude.rstrip("\n")
              + ("\n" if existing_exclude else "")
              + ".mobius-identity-migration\n",
              encoding="utf-8",
            )
          entry = source_dir / "index.jsx"
          # The marker proves this directory belongs to this migration, so a
          # partial prior write is safe to replace with the stored revision.
          entry.write_text(jsx_source, encoding="utf-8")
          if entry.read_text(encoding="utf-8") != jsx_source:
            raise RuntimeError(
              f"cannot require app identity: legacy source for app {app_id} "
              "does not match its stored revision"
            )
          app_git.commit_local(
            source_dir, "Materialize legacy app source identity"
          )
          if app_git.worktree_dirty(source_dir):
            raise RuntimeError(
              "cannot require app identity: materialized source for app "
              f"{app_id} "
              "is not clean"
            )
          marker.unlink(missing_ok=True)
        except Exception:
          # Deliberately retain the marker: it is the crash/retry ownership
          # proof and is excluded from app history once Git exists.
          raise
        if app_git.worktree_dirty(source_dir):
          raise RuntimeError(
            "cannot require app identity: materialized source for app "
            f"{app_id} "
            "is not clean"
          )
      conn.execute(text(
        "UPDATE apps SET source_dir = :source_dir WHERE id = :app_id"
      ), {
        "source_dir": str(source_dir),
        "app_id": app_id,
      })
    invalid = conn.execute(text(
      "SELECT COUNT(*) FROM apps "
      "WHERE slug IS NULL OR length(trim(slug)) = 0 "
      "OR source_dir IS NULL OR length(trim(source_dir)) = 0"
    )).scalar_one()
    if invalid:
      raise RuntimeError(
        f"cannot require app identity: {invalid} app row(s) are incomplete"
      )
    duplicate_sources = conn.execute(text(
      "SELECT source_dir FROM apps GROUP BY source_dir HAVING COUNT(*) > 1"
    )).all()
    if duplicate_sources:
      raise RuntimeError(
        "cannot require app identity: duplicate source_dir values exist"
      )
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS ix_apps_source_dir "
      "ON apps (source_dir)"
    ))
    if eng.dialect.name == "sqlite":
      predicate = (
        "NEW.slug IS NULL OR length(trim(NEW.slug)) = 0 "
        "OR NEW.source_dir IS NULL OR length(trim(NEW.source_dir)) = 0"
      )
      conn.execute(text(
        "CREATE TRIGGER IF NOT EXISTS apps_require_identity_insert "
        f"BEFORE INSERT ON apps WHEN {predicate} BEGIN "
        "SELECT RAISE(ABORT, 'apps require slug and source_dir'); END"
      ))
      conn.execute(text(
        "CREATE TRIGGER IF NOT EXISTS apps_require_identity_update "
        f"BEFORE UPDATE OF slug, source_dir ON apps WHEN {predicate} BEGIN "
        "SELECT RAISE(ABORT, 'apps require slug and source_dir'); END"
      ))
    elif eng.dialect.name == "postgresql":
      conn.execute(text(
        "ALTER TABLE apps ALTER COLUMN slug SET NOT NULL"
      ))
      conn.execute(text(
        "ALTER TABLE apps ALTER COLUMN source_dir SET NOT NULL"
      ))
      checks = {
        item.get("name")
        for item in sa_inspect(conn).get_check_constraints("apps")
      }
      if "ck_apps_slug_nonempty" not in checks:
        conn.execute(text(
          "ALTER TABLE apps ADD CONSTRAINT ck_apps_slug_nonempty "
          "CHECK (length(trim(slug)) > 0)"
        ))
      if "ck_apps_source_dir_nonempty" not in checks:
        conn.execute(text(
          "ALTER TABLE apps ADD CONSTRAINT ck_apps_source_dir_nonempty "
          "CHECK (length(trim(source_dir)) > 0)"
        ))


def _add_chat_has_messages(eng) -> None:
  """Materialize transcript emptiness for the drawer's hot list query."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chats")}
  if "has_messages" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE chats ADD COLUMN has_messages BOOLEAN "
      "NOT NULL DEFAULT FALSE"
    ))
    # One deliberate upgrade-time scan replaces the same scan on every drawer
    # refresh. Inspect the JSON value rather than relying on its serialization.
    if "messages" in columns:
      conn.execute(text(
        "UPDATE chats SET has_messages = CASE "
        "WHEN json_array_length(messages) > 0 "
        "THEN TRUE ELSE FALSE END"
      ))


def _create_chat_search_tables(eng) -> None:
  """Install the disposable normalized search schema for each database."""
  from sqlalchemy import text

  dialect = eng.dialect.name
  if dialect not in {"sqlite", "postgresql"}:
    raise RuntimeError(f"unsupported chat-search database: {dialect}")

  # Search rows are derived from chats. Replace the runtime-created generation
  # once rather than preserving a permanent schema detector in the
  # request path; the first search repopulates these empty canonical tables.
  with eng.begin() as conn:
    if dialect == "sqlite":
      conn.execute(text("DROP TABLE IF EXISTS chat_search_fts"))
    for table_name in (
      "chat_search_docs",
      "chat_search_state",
      "chat_search_meta",
    ):
      conn.execute(text(f"DROP TABLE IF EXISTS {table_name}"))

    id_type = "INTEGER" if dialect == "sqlite" else "BIGSERIAL"
    conn.execute(text(
      "CREATE TABLE chat_search_docs ("
      f"id {id_type} PRIMARY KEY, "
      "chat_id VARCHAR(64) NOT NULL, "
      "msg_idx INTEGER NOT NULL, "
      "ts BIGINT, "
      "role VARCHAR(16), "
      "text TEXT NOT NULL"
      ")"
    ))
    # One composite index owns both row identity and chat-local scans; a
    # separate chat_id index would duplicate its leftmost prefix.
    conn.execute(text(
      "CREATE UNIQUE INDEX ix_chat_search_docs_chat_message "
      "ON chat_search_docs (chat_id, msg_idx)"
    ))
    conn.execute(text(
      "CREATE TABLE chat_search_state ("
      "chat_id VARCHAR(64) PRIMARY KEY, "
      "indexed_updated_at TEXT NOT NULL"
      ")"
    ))

    if dialect == "sqlite":
      conn.execute(text(
        "CREATE VIRTUAL TABLE chat_search_fts USING fts5("
        "text, content='chat_search_docs', content_rowid='id', "
        "tokenize='unicode61 remove_diacritics 2'"
        ")"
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
        "VALUES ('delete', old.id, old.text); "
        "END"
      ))


def _add_connectors_table(eng) -> None:
  """Create the provider-neutral MCP registry without replacing preview rows."""
  from app.models import Connector

  Connector.__table__.create(bind=eng, checkfirst=True)


def _add_connector_capability_identity(eng) -> None:
  """Give every connector an immutable identity for broker authorization."""
  import secrets
  from sqlalchemy import inspect as sa_inspect, text

  columns = {
    column["name"] for column in sa_inspect(eng).get_columns("connectors")
  }
  with eng.begin() as conn:
    if "capability_id" not in columns:
      conn.execute(text(
        "ALTER TABLE connectors ADD COLUMN capability_id VARCHAR(64) NULL"
      ))
    rows = conn.execute(text(
      "SELECT id FROM connectors "
      "WHERE capability_id IS NULL OR length(trim(capability_id)) = 0"
    )).all()
    for (connector_id,) in rows:
      conn.execute(text(
        "UPDATE connectors SET capability_id = :capability_id WHERE id = :id"
      ), {
        "capability_id": secrets.token_hex(32),
        "id": connector_id,
      })
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS ix_connectors_capability_id "
      "ON connectors (capability_id)"
    ))
    if eng.dialect.name == "postgresql":
      conn.execute(text(
        "ALTER TABLE connectors ALTER COLUMN capability_id SET NOT NULL"
      ))
    elif eng.dialect.name == "sqlite":
      predicate = (
        "NEW.capability_id IS NULL "
        "OR length(trim(NEW.capability_id)) = 0"
      )
      conn.execute(text(
        "CREATE TRIGGER IF NOT EXISTS connectors_require_capability_insert "
        f"BEFORE INSERT ON connectors WHEN {predicate} BEGIN "
        "SELECT RAISE(ABORT, 'connectors require capability_id'); END"
      ))
      conn.execute(text(
        "CREATE TRIGGER IF NOT EXISTS connectors_require_capability_update "
        f"BEFORE UPDATE OF capability_id ON connectors WHEN {predicate} BEGIN "
        "SELECT RAISE(ABORT, 'connectors require capability_id'); END"
      ))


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


def _add_connector_oauth_gcloud_fields(eng) -> None:
  """Add the Google-account (gcloud) sign-in fields to ``connector_oauth``.

  Additive and idempotent: each column is inspector-gated so a re-run no-ops,
  and existing browser-flow grants keep working unchanged (auth_mode defaults
  to ``browser``). ``connector_oauth`` may not exist yet on an install that has
  never added an OAuth connection; ``create_all`` builds it with these columns
  already present, so skip the ALTERs entirely in that case.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "connector_oauth" not in inspector.get_table_names():
    return
  columns = {c["name"] for c in inspector.get_columns("connector_oauth")}
  additions = (
    ("auth_mode",
     "ALTER TABLE connector_oauth ADD COLUMN auth_mode VARCHAR(16) "
     "NOT NULL DEFAULT 'browser'"),
    ("client_id",
     "ALTER TABLE connector_oauth ADD COLUMN client_id VARCHAR(512) NULL"),
    ("client_secret_encrypted",
     "ALTER TABLE connector_oauth ADD COLUMN client_secret_encrypted TEXT NULL"),
    ("user_project",
     "ALTER TABLE connector_oauth ADD COLUMN user_project VARCHAR(256) NULL"),
  )
  with eng.begin() as conn:
    for name, ddl in additions:
      if name not in columns:
        conn.execute(text(ddl))


def _add_app_connections_manage(eng) -> None:
  """Grant column for the Connections mini-app's registry access.

  Numbered migration, NOT a ``_converge_legacy_schema`` ALTER: 0001 is a
  recorded one-shot, so a column added there never reaches a database that
  already ran it — the exact gap behind the 2026-08-04 silent-turn outage.
  Schema-gated for the hand-patched production database and for fresh
  installs whose tables are created from ORM metadata.
  """
  from sqlalchemy import inspect as sa_inspect, text

  columns = {
    column["name"] for column in sa_inspect(eng).get_columns("apps")
  }
  if "connections_manage" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE apps ADD COLUMN connections_manage BOOLEAN "
      "NOT NULL DEFAULT FALSE"
    ))


def _add_app_connect_manage(eng) -> None:
  """Grant column for the Connect mini-app's external-machine access."""
  from sqlalchemy import inspect as sa_inspect, text

  columns = {
    column["name"] for column in sa_inspect(eng).get_columns("apps")
  }
  if "connect_manage" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE apps ADD COLUMN connect_manage BOOLEAN "
      "NOT NULL DEFAULT FALSE"
    ))


def _add_app_accepted_consent(eng) -> None:
  """Add the first-open consent record and grandfather every installed app.

  Existing apps keep exactly what they hold today: their current contract
  becomes their accepted copy, marked as coming from this migration, so an
  upgrade never asks anything about an app the owner already runs.
  """
  import json
  from sqlalchemy import inspect as sa_inspect, text

  columns = {
    column["name"] for column in sa_inspect(eng).get_columns("apps")
  }
  if "accepted_consent" not in columns:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN accepted_consent JSON"))
  columns |= {"accepted_consent"}
  if "capability_contract" not in columns:
    return
  templates_column = (
    "project_templates_json" if "project_templates_json" in columns else "NULL"
  )
  now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
  with eng.begin() as conn:
    rows = conn.execute(text(
      f"SELECT id, capability_contract, {templates_column} FROM apps "
      "WHERE accepted_consent IS NULL AND capability_contract IS NOT NULL"
    )).fetchall()
    for app_id, contract, templates in rows:
      try:
        parsed = json.loads(contract) if isinstance(contract, str) else contract
      except ValueError:
        continue
      if not isinstance(parsed, dict):
        continue
      record = {
        "contract": parsed,
        "project_builders": bool(templates) and templates not in ("null", "[]", "{}"),
        "digest": None,
        "at": now,
        "via": "migration",
      }
      conn.execute(
        text("UPDATE apps SET accepted_consent = :record WHERE id = :id"),
        {"record": json.dumps(record), "id": app_id},
      )


def _add_owner_auth_mode(eng) -> None:
  """Add the durable owner login mode (models.Owner.auth_mode).

  Column-existence gated so it is a no-op on a fresh install whose owner table
  was built from ORM metadata, and safe to retry after a crash. Every existing
  row defaults to 'local', so behaviour is byte-identical until an operator
  flips an owner to 'mobius' host-side.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "owner" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("owner")}
  if "auth_mode" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE owner ADD COLUMN auth_mode VARCHAR(16) "
      "NOT NULL DEFAULT 'local'"
    ))


def _add_chat_active_assistant_identity(eng) -> None:
  """Add the scalar owner of regenerable assistant browser state.

  A pending question is the stronger protocol boundary, so locate the exact
  unanswered card it names first. Otherwise backfill from the bounded live
  snapshot. Rows whose exact parked-question owner predates assistant message
  ids stay null here: startup repairs that transcript through the chat-writer
  actor, then stores both identities in one serialized transaction. Schema
  migrations never rewrite ``Chat.messages``.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chats")}
  with eng.begin() as conn:
    if "active_assistant_message_id" not in columns:
      conn.execute(text(
        "ALTER TABLE chats ADD COLUMN "
        "active_assistant_message_id VARCHAR(128) NULL"
      ))
      columns.add("active_assistant_message_id")
    if not {"id", "messages"}.issubset(columns):
      return
    # Keep the common upgrade path scalar-only. Historical transcripts can be
    # large; hydrate one only for the small set of chats actually parked on a
    # question instead of pulling every chat blob through the migration.
    selected = ["id"]
    if "live_assistant" in columns:
      selected.append("live_assistant")
    if "pending_question_id" in columns:
      selected.append("pending_question_id")
    filters = ["active_assistant_message_id IS NULL"]
    if "deleted_at" in columns:
      filters.append("deleted_at IS NULL")
    rows = conn.execute(text(
      "SELECT " + ", ".join(selected) + " FROM chats WHERE "
      + " AND ".join(filters)
    )).mappings().all()

    def decoded(value):
      if not isinstance(value, str):
        return value
      try:
        return json.loads(value)
      except (TypeError, ValueError, json.JSONDecodeError):
        return None

    def bounded_id(value):
      return value if isinstance(value, str) and 0 < len(value) <= 128 else None

    for row in rows:
      owner_id = None
      pending_question_id = row.get("pending_question_id")
      if isinstance(pending_question_id, str):
        raw_messages = conn.execute(text(
          "SELECT messages FROM chats WHERE id = :chat_id"
        ), {"chat_id": row["id"]}).scalar_one_or_none()
        messages = decoded(raw_messages)
        if isinstance(messages, list):
          for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if not isinstance(message, dict) or message.get("hidden"):
              continue
            if message.get("role") != "assistant":
              continue
            matching_question = any(
              isinstance(block, dict)
              and block.get("type") == "question"
              and block.get("question_id") == pending_question_id
              and not block.get("answers")
              for block in (message.get("blocks") or [])
            )
            if matching_question:
              owner_id = bounded_id(message.get("id"))
              break
      if owner_id is None:
        live = decoded(row.get("live_assistant"))
        if isinstance(live, dict):
          owner_id = bounded_id(live.get("id"))
      if owner_id is not None:
        conn.execute(text(
          "UPDATE chats SET active_assistant_message_id = :owner_id "
          "WHERE id = :chat_id AND active_assistant_message_id IS NULL"
        ), {"chat_id": row["id"], "owner_id": owner_id})


def _add_chat_pending_question_id(eng) -> None:
  """Add the durable open-AskUserQuestion marker (models.Chat).

  Backfill only chats with a nonterminal durable run and an unanswered question
  in their latest visible assistant message. That preserves a question parked
  at upgrade without reviving historical cards on completed chats.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chats")}
  if "pending_question_id" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE chats ADD COLUMN pending_question_id VARCHAR(64) NULL"
    ))
    tables = set(inspector.get_table_names())
    if "chat_runs" not in tables or not {"id", "messages"}.issubset(columns):
      return
    run_columns = {
      column["name"] for column in inspector.get_columns("chat_runs")
    }
    if not {"chat_id", "status"}.issubset(run_columns):
      return
    active_rows = conn.execute(text(
      "SELECT c.id, c.messages FROM chats c "
      "WHERE c.pending_question_id IS NULL "
      + ("AND c.deleted_at IS NULL " if "deleted_at" in columns else "")
      + "AND EXISTS ("
      "SELECT 1 FROM chat_runs r WHERE r.chat_id = c.id "
      "AND r.status IN ('running', 'parked', 'resume_pending'))"
    )).all()
    for chat_id, raw_messages in active_rows:
      try:
        messages = (
          json.loads(raw_messages)
          if isinstance(raw_messages, str)
          else list(raw_messages or [])
        )
      except (TypeError, ValueError, json.JSONDecodeError):
        continue
      question_id = None
      for message in reversed(messages):
        if not isinstance(message, dict) or message.get("hidden"):
          continue
        if message.get("role") != "assistant":
          break
        for block in reversed(message.get("blocks") or []):
          if not isinstance(block, dict):
            continue
          candidate = block.get("question_id")
          if (
            block.get("type") == "question"
            and not block.get("answers")
            and isinstance(candidate, str)
            and 0 < len(candidate) <= 64
          ):
            question_id = candidate
            break
        break
      if question_id is not None:
        conn.execute(text(
          "UPDATE chats SET pending_question_id = :question_id "
          "WHERE id = :chat_id AND pending_question_id IS NULL"
        ), {"chat_id": chat_id, "question_id": question_id})


def _add_delegation_parent_wake(eng) -> None:
  """Add the delegation parent auto-wake columns (models.Delegation).

  ``notify_parent_on_complete`` (opt-in, default FALSE) and ``parent_woken_at``
  (nullable retry latch). Existing rows keep the safe defaults: no wake
  fires for delegations created before the upgrade.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "delegations" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("delegations")}
  with eng.begin() as conn:
    if "notify_parent_on_complete" not in columns:
      conn.execute(text(
        "ALTER TABLE delegations ADD COLUMN notify_parent_on_complete "
        "BOOLEAN NOT NULL DEFAULT FALSE"
      ))
    if "parent_woken_at" not in columns:
      conn.execute(text(
        "ALTER TABLE delegations ADD COLUMN parent_woken_at DATETIME NULL"
      ))


def _add_app_hosted_publication(eng) -> None:
  """Replace the live public flag with an immutable hosted snapshot."""
  from sqlalchemy import JSON as SAJSON, bindparam, inspect as sa_inspect, text
  from app.app_capabilities import (
    capability_digest,
    public_access_declaration_from_contract,
  )
  from app.compiler import publish_public_bundle

  inspector = sa_inspect(eng)
  if "apps" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("apps")}
  with eng.begin() as conn:
    additions = {
      "published_manifest_url": "VARCHAR(1024) NULL",
      "public_name": "VARCHAR(255) NULL",
      "public_bundle_path": "VARCHAR(512) NULL",
      "public_bundle_digest": "VARCHAR(64) NULL",
      "public_source_commit": "VARCHAR(64) NULL",
      "public_access_contract": "JSON NULL",
      "public_access_digest": "VARCHAR(64) NULL",
      "public_token_nonce": "VARCHAR(32) NULL",
      "public_published_at": "DATETIME NULL",
    }
    for name, declaration in additions.items():
      if name not in columns:
        conn.execute(text(f"ALTER TABLE apps ADD COLUMN {name} {declaration}"))
        columns.add(name)

    # The outbound distribution field was renamed before the hosted feature
    # merged. Preserve local developer-instance data, then retire the old name;
    # no runtime reads both shapes.
    if "share_manifest_url" in columns:
      conn.execute(text(
        "UPDATE apps SET published_manifest_url = share_manifest_url "
        "WHERE published_manifest_url IS NULL"
      ))

    if "capability_contract" in columns:
      rows = conn.execute(text(
        "SELECT id, capability_contract FROM apps "
        "WHERE capability_contract IS NOT NULL"
      )).fetchall()
      update_contract = text(
        "UPDATE apps SET capability_contract = :contract WHERE id = :app_id"
      ).bindparams(bindparam("contract", type_=SAJSON))
      for app_id, contract in rows:
        upgraded = _upgrade_app_capability_contract(contract)
        if upgraded is not None:
          conn.execute(update_contract, {"contract": upgraded, "app_id": app_id})

    # Owners who tried the unmerged boolean version keep one exact snapshot of
    # what was live at migration time. Missing/legacy bundles fail private: a
    # publication without executable bytes is not durable state.
    required = {
      "public_enabled", "compiled_path", "source_commit", "capability_contract",
    }
    if required.issubset(columns):
      active = conn.execute(text(
        "SELECT id, name, compiled_path, source_commit, capability_contract "
        "FROM apps WHERE public_enabled = TRUE"
      )).fetchall()
      publish_row = text(
        "UPDATE apps SET public_name = :public_name, "
        "public_bundle_path = :bundle_path, "
        "public_bundle_digest = :bundle_digest, "
        "public_source_commit = :source_commit, "
        "public_access_contract = :contract, "
        "public_access_digest = :contract_digest, "
        "public_token_nonce = :token_nonce, "
        "public_published_at = :published_at WHERE id = :app_id"
      ).bindparams(bindparam("contract", type_=SAJSON))
      for app_id, name, compiled_path, source_commit, contract in active:
        if isinstance(contract, str):
          try:
            contract = json.loads(contract)
          except json.JSONDecodeError:
            contract = {}
        contract = contract if isinstance(contract, dict) else {}
        try:
          bundle_path, bundle_digest = publish_public_bundle(app_id, compiled_path)
        except (OSError, ValueError):
          continue
        public_access = public_access_declaration_from_contract(contract)
        conn.execute(publish_row, {
          "public_name": name,
          "bundle_path": str(bundle_path),
          "bundle_digest": bundle_digest,
          "source_commit": source_commit,
          "contract": public_access,
          "contract_digest": capability_digest(public_access),
          "token_nonce": secrets.token_hex(16),
          "published_at": datetime.now(UTC).replace(tzinfo=None),
          "app_id": app_id,
        })

    for retired in ("share_manifest_url", "public_enabled"):
      if retired in columns:
        conn.execute(text(f"ALTER TABLE apps DROP COLUMN {retired}"))


def _repair_chat_retention_orphans(eng) -> None:
  """Finish chat purges performed before workflow-aware retention existed.

  Older releases could hard-delete a controller or child chat without removing
  its Gauntlet/Delegation graph. They could also leave optional Autopilot links
  and lifecycle rows pointing at already-purged chat/run rows. Current
  ``chat_retention`` removes the whole graph in one transaction; this one-shot
  repair gives databases upgraded from the older behavior that same terminal
  state instead of carrying corrupt compatibility data forever.

  The graph expansion is deliberately data-driven. A broken workflow may have
  nested delegated children, or a task may be the only surviving edge between
  an otherwise-valid run and an orphaned delegation. Once any control edge is
  invalid, reclaim its entire workflow-owned branch just as the current hard
  purge does. Ordinary chats are never inferred abandoned by age or content.
  """
  from sqlalchemy import bindparam, inspect as sa_inspect, text

  tables = set(sa_inspect(eng).get_table_names())
  if "chats" not in tables:
    return

  def _rows(conn, table: str, columns: str):
    if table not in tables:
      return []
    return conn.execute(text(f"SELECT {columns} FROM {table}")).all()

  def _delete_ids(conn, table: str, column: str, values: set[str]) -> None:
    if table not in tables or not values:
      return
    ordered = sorted(values)
    statement = text(
      f"DELETE FROM {table} WHERE {column} IN :values"
    ).bindparams(bindparam("values", expanding=True))
    # Stay below conservative SQLite/PostgreSQL parameter limits on a database
    # carrying many years of legacy workflow artifacts.
    for offset in range(0, len(ordered), 500):
      conn.execute(statement, {"values": ordered[offset:offset + 500]})

  reclaimed_chat_ids: set[str] = set()
  with eng.begin() as conn:
    # SQLite's driver does not begin on SELECT. Hold one write transaction
    # across the baseline and cleanup so concurrent writes cannot change debt.
    before_violations = set()
    if eng.dialect.name == "sqlite":
      conn.exec_driver_sql("BEGIN IMMEDIATE")
      before_violations = set(conn.exec_driver_sql("PRAGMA foreign_key_check"))
    chat_ids = {str(row[0]) for row in _rows(conn, "chats", "id")}
    delegations = {
      str(row[0]): (str(row[1]), str(row[2]))
      for row in _rows(
        conn, "delegations", "id, parent_chat_id, child_chat_id",
      )
    }
    gauntlets = {
      str(row[0]): str(row[1])
      for row in _rows(conn, "gauntlet_runs", "id, parent_chat_id")
    }
    tasks = [
      (str(row[0]), str(row[1]), str(row[2]) if row[2] is not None else None)
      for row in _rows(
        conn, "gauntlet_tasks", "id, gauntlet_run_id, delegation_id",
      )
    ]

    delete_delegations = {
      delegation_id
      for delegation_id, (parent_id, child_id) in delegations.items()
      if parent_id not in chat_ids or child_id not in chat_ids
    }
    delete_gauntlets = {
      gauntlet_id
      for gauntlet_id, parent_id in gauntlets.items()
      if parent_id not in chat_ids
    }
    delete_tasks = {
      task_id
      for task_id, gauntlet_id, delegation_id in tasks
      if gauntlet_id not in gauntlets
      or (delegation_id is not None and delegation_id not in delegations)
    }
    # A task whose other control parent already disappeared identifies the
    # surviving side as part of that same incomplete workflow, not as a new
    # standalone authority.
    for task_id, gauntlet_id, delegation_id in tasks:
      if task_id not in delete_tasks:
        continue
      if gauntlet_id in gauntlets:
        delete_gauntlets.add(gauntlet_id)
      if delegation_id in delegations:
        delete_delegations.add(delegation_id)

    while True:
      before = (
        len(reclaimed_chat_ids), len(delete_delegations),
        len(delete_gauntlets), len(delete_tasks),
      )
      reclaimed_chat_ids.update(
        child_id
        for delegation_id, (_parent_id, child_id) in delegations.items()
        if delegation_id in delete_delegations and child_id in chat_ids
      )
      delete_gauntlets.update(
        gauntlet_id
        for gauntlet_id, parent_id in gauntlets.items()
        if parent_id in reclaimed_chat_ids
      )
      delete_delegations.update(
        delegation_id
        for delegation_id, (parent_id, child_id) in delegations.items()
        if parent_id in reclaimed_chat_ids or child_id in reclaimed_chat_ids
      )
      for task_id, gauntlet_id, delegation_id in tasks:
        if (
          gauntlet_id in delete_gauntlets
          or delegation_id in delete_delegations
        ):
          delete_tasks.add(task_id)
          if gauntlet_id in gauntlets:
            delete_gauntlets.add(gauntlet_id)
          if delegation_id in delegations:
            delete_delegations.add(delegation_id)
      after = (
        len(reclaimed_chat_ids), len(delete_delegations),
        len(delete_gauntlets), len(delete_tasks),
      )
      if after == before:
        break

    if "contribution_autopilot" in tables:
      # The follow-up chat is a convenience pointer, not the Autopilot record's
      # identity. Preserve the ledger while clearing both old and newly-reclaimed
      # targets.
      conn.execute(text(
        "UPDATE contribution_autopilot SET followup_chat_id = NULL "
        "WHERE followup_chat_id IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM chats c WHERE c.id = followup_chat_id)"
      ))
      if reclaimed_chat_ids:
        statement = text(
          "UPDATE contribution_autopilot SET followup_chat_id = NULL "
          "WHERE followup_chat_id IN :values"
        ).bindparams(bindparam("values", expanding=True))
        ordered = sorted(reclaimed_chat_ids)
        for offset in range(0, len(ordered), 500):
          conn.execute(statement, {"values": ordered[offset:offset + 500]})

    _delete_ids(conn, "gauntlet_tasks", "id", delete_tasks)
    _delete_ids(conn, "gauntlet_runs", "id", delete_gauntlets)
    _delete_ids(conn, "delegations", "id", delete_delegations)

    if "agent_lifecycle_events" in tables:
      conn.execute(text(
        "DELETE FROM agent_lifecycle_events "
        "WHERE NOT EXISTS ("
        "SELECT 1 FROM chats c WHERE c.id = agent_lifecycle_events.chat_id"
        ") OR (chat_run_id IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM chat_runs r "
        "WHERE r.id = agent_lifecycle_events.chat_run_id))"
      ))

    if reclaimed_chat_ids:
      # Match the current hard-purge dependency order. Lifecycle events also
      # bind ChatRun, so remove them before the run rows even if corrupt legacy
      # data gave the event a mismatched chat_id.
      if "agent_lifecycle_events" in tables and "chat_runs" in tables:
        statement = text(
          "DELETE FROM agent_lifecycle_events WHERE chat_id IN :values "
          "OR chat_run_id IN (SELECT id FROM chat_runs "
          "WHERE chat_id IN :values)"
        ).bindparams(bindparam("values", expanding=True))
        ordered = sorted(reclaimed_chat_ids)
        for offset in range(0, len(ordered), 500):
          conn.execute(statement, {"values": ordered[offset:offset + 500]})
      for table in (
        "chat_embed_grants",
        "agent_lifecycle_run_updates",
        "tool_outputs",
        "thinking_traces",
        "chat_session_links",
        "chat_runs",
        "chat_search_docs",
        "chat_search_state",
      ):
        _delete_ids(conn, table, "chat_id", reclaimed_chat_ids)
      _delete_ids(conn, "chats", "id", reclaimed_chat_ids)

    if eng.dialect.name == "sqlite":
      after_violations = set(conn.exec_driver_sql("PRAGMA foreign_key_check"))
      # Validate the edges this repair owns, not every FK on these tables
      # (for example their independent app references). Also reject new debt
      # anywhere: equal counts must not conceal a different orphan. This
      # migration only deletes/updates rows, so row identities stay stable.
      owned_edges = {
        ("delegations", "chats"),
        ("gauntlet_runs", "chats"),
        ("gauntlet_tasks", "gauntlet_runs"),
        ("gauntlet_tasks", "delegations"),
        ("contribution_autopilot", "chats"),
        ("agent_lifecycle_events", "chats"),
        ("agent_lifecycle_events", "chat_runs"),
      }
      violations = (after_violations - before_violations) | {
        row for row in after_violations if (row[0], row[2]) in owned_edges
      }
      if violations:
        kinds = sorted({f"{row[0]}->{row[2]}" for row in violations})
        raise RuntimeError(
          "chat-retention repair left owned or introduced foreign-key violations: "
          + ", ".join(kinds)
        )

  # The database commit is authoritative. Derived filesystem state follows the
  # same best-effort rule as normal retention and never risks erasing a chat
  # whose database transaction could still roll back.
  if reclaimed_chat_ids:
    import shutil

    # Keep this historical migration self-contained. Calling the ordinary
    # retention helper would make a future cleanup refactor silently rewrite
    # what an already-published database migration does.
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    for chat_id in sorted(reclaimed_chat_ids):
      shutil.rmtree(data_dir / "chats" / chat_id, ignore_errors=True)
      shutil.rmtree(
        data_dir / "agent-browser-profiles" / f"chat-{chat_id}",
        ignore_errors=True,
      )
      shutil.rmtree(
        data_dir / "shared" / "memory" / "chats" / chat_id,
        ignore_errors=True,
      )


def _add_app_project_templates(eng) -> None:
  """Persist validated manifest project-template declarations on App rows."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "apps" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("apps")}
  if "project_templates_json" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE apps ADD COLUMN project_templates_json JSON NULL"
      ))


def _add_project_artifacts(eng) -> None:
  """Persist the per-project artifact registry and build status.

  Additive and idempotent: the column is inspector-gated so a re-run no-ops.
  ``create_all`` builds a fresh projects table with the column already present,
  so this ALTER only covers an already-deployed projects table. Nullable with no
  backfill — every existing row reads NULL as "no artifacts yet." Project files
  (including the ``artifacts/`` output trees) live outside the database and are
  untouched.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "projects" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("projects")}
  if "artifacts_json" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE projects ADD COLUMN artifacts_json JSON NULL"
      ))


def _add_project_color(eng) -> None:
  """Add an optional owner-chosen color to project identity controls.

  Existing projects remain NULL and continue following the instance accent.
  The inspector gate makes a retry and a fresh ORM-created database no-ops.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "projects" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("projects")}
  if "color" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE projects ADD COLUMN color VARCHAR(7) NULL"
      ))


def _add_project_chat_collection(eng) -> None:
  """Move Projects from one required primary chat to zero-or-more chats.

  Existing primary chats are preserved and associated through
  ``chats.project_id``. SQLite cannot drop a NOT NULL constraint in place, so
  its small metadata-only Projects table is rebuilt transactionally. Project
  files remain outside the database and are untouched.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if not {"projects", "chats"}.issubset(tables):
    return
  project_columns = {
    column["name"]: column for column in inspector.get_columns("projects")
  }
  if not project_columns["chat_id"].get("nullable", True):
    if eng.dialect.name == "sqlite":
      # No table points at Projects before this migration. Rebuild it before
      # adding chats.project_id so SQLite cannot retarget an incoming FK to the
      # temporary table name during ALTER TABLE RENAME.
      raw = eng.raw_connection()
      try:
        cursor = raw.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("ALTER TABLE projects RENAME TO projects__pre_0021")
        cursor.execute(
          "CREATE TABLE projects ("
          "id VARCHAR(64) NOT NULL PRIMARY KEY, "
          "name VARCHAR(256) NOT NULL, "
          "project_type VARCHAR(128) NOT NULL, "
          "root_path VARCHAR(1024) NOT NULL UNIQUE, "
          "chat_id VARCHAR(64) NULL UNIQUE REFERENCES chats(id), "
          "source_app_id INTEGER NULL REFERENCES apps(id) ON DELETE SET NULL, "
          "template_snapshot_json JSON NOT NULL, "
          "legacy_source_json JSON NULL, "
          "deleted_at DATETIME NULL, "
          "created_at DATETIME NULL, "
          "updated_at DATETIME NULL"
          ")"
        )
        cursor.execute(
          "INSERT INTO projects "
          "(id, name, project_type, root_path, chat_id, source_app_id, "
          "template_snapshot_json, legacy_source_json, deleted_at, created_at, updated_at) "
          "SELECT id, name, project_type, root_path, chat_id, source_app_id, "
          "template_snapshot_json, legacy_source_json, deleted_at, created_at, updated_at "
          "FROM projects__pre_0021"
        )
        cursor.execute("DROP TABLE projects__pre_0021")
        cursor.execute("CREATE INDEX ix_projects_chat_id ON projects (chat_id)")
        cursor.execute("CREATE INDEX ix_projects_source_app_id ON projects (source_app_id)")
        raw.commit()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
      except Exception:
        raw.rollback()
        raise
      finally:
        raw.close()
    else:
      with eng.begin() as conn:
        conn.execute(text(
          "ALTER TABLE projects ALTER COLUMN chat_id DROP NOT NULL"
        ))

  inspector = sa_inspect(eng)
  chat_columns = {column["name"] for column in inspector.get_columns("chats")}
  with eng.begin() as conn:
    if "project_id" not in chat_columns:
      if eng.dialect.name == "sqlite":
        conn.execute(text(
          "ALTER TABLE chats ADD COLUMN project_id VARCHAR(64) NULL"
        ))
      else:
        conn.execute(text(
          "ALTER TABLE chats ADD COLUMN project_id VARCHAR(64) NULL"
        ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_chats_project_id ON chats (project_id)"
    ))
    conn.execute(text(
      "UPDATE chats SET project_id = ("
      "SELECT projects.id FROM projects WHERE projects.chat_id = chats.id"
      ") WHERE project_id IS NULL AND EXISTS ("
      "SELECT 1 FROM projects WHERE projects.chat_id = chats.id"
      ")"
    ))
    conn.execute(text("UPDATE projects SET chat_id = NULL WHERE chat_id IS NOT NULL"))


def _add_chat_goal_dismissal(eng) -> None:
  """Give Goal presentation a first-class chat-owned dismissal pointer."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chats")}
  if "dismissed_goal_id" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE chats ADD COLUMN dismissed_goal_id VARCHAR(64) NULL"
    ))


def _retire_restart_resume_toggle(eng) -> None:
  """Retire the owner restart-resume seed and lift chats a toggle latched off.

  Restart continuation is now always on with no owner toggle. Earlier installs
  carried an ``auto_resume_on_restart_default`` owner seed and let a per-chat
  toggle latch continuation off. Lift every chat a prior toggle latched off —
  EXCEPT a cancelled delegation child, whose ``False`` is an internal
  do-not-resurrect latch owned by ``delegations.mark_cancelled`` — then drop the
  dead seed column. Guarded on the seed column's presence, so it no-ops on any
  database that never carried it.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if "owner" not in tables:
    return
  owner_cols = {c["name"] for c in inspector.get_columns("owner")}
  if "auto_resume_on_restart_default" not in owner_cols:
    return
  # The data lift and schema retirement are one migration outcome. If the
  # column drop fails (for example because the database is locked), roll the
  # lift back and let the migration ledger retry the complete operation later.
  with eng.begin() as conn:
    if "chats" in tables:
      if "delegations" in tables:
        conn.execute(text(
          "UPDATE chats SET auto_resume_on_restart = 1 "
          "WHERE auto_resume_on_restart = 0 AND id NOT IN ("
          "SELECT child_chat_id FROM delegations "
          "WHERE cancelled_at IS NOT NULL AND child_chat_id IS NOT NULL)"
        ))
      else:
        conn.execute(text(
          "UPDATE chats SET auto_resume_on_restart = 1 "
          "WHERE auto_resume_on_restart = 0"
        ))
    conn.execute(text(
      "ALTER TABLE owner DROP COLUMN auto_resume_on_restart_default"
    ))


def _pin_established_legacy_chat_models(eng) -> None:
  """Replace the retired interactive SDK default with explicit chat choices.

  Chats that already completed an assistant turn before model selection became
  mandatory were allowed to persist no model at all. Pin only those established
  conversations to an explicit model the owner has already chosen for the same
  provider. Empty chats keep the intentional first-send selection prompt, while
  deleted and already-explicit chats remain byte-for-byte unchanged.

  The current shared picker file is the strongest source for its provider. For
  the other provider, the most recently used explicit owner chat is the best
  durable evidence available: historical SDK defaults were never recorded.
  """
  from sqlalchemy import JSON as SAJSON, bindparam, inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if "chats" not in tables:
    return
  columns = {column["name"] for column in inspector.get_columns("chats")}
  required = {"id", "provider", "messages", "agent_settings_json"}
  if not required.issubset(columns):
    return

  invalid_json = object()

  def decoded_json(value):
    if isinstance(value, str):
      try:
        return json.loads(value)
      except (TypeError, ValueError):
        return invalid_json
    return value

  def model_provider(model):
    if not isinstance(model, str) or not model.strip():
      return None
    normalized = model.strip()
    if normalized.startswith("claude-"):
      return "claude"
    if normalized.startswith("gpt-"):
      return "codex"
    if normalized == "inkling":
      return "mobius"
    return None

  provider_ids = {"claude", "codex", "mobius"}
  selected_models = {}

  # The shared file contains the latest picker choice. Associate a future or
  # custom model id with owner.provider unless its known prefix contradicts it.
  owner_provider = None
  if "owner" in tables:
    owner_columns = {
      column["name"] for column in inspector.get_columns("owner")
    }
    if "provider" in owner_columns:
      with eng.connect() as conn:
        owner_provider = conn.execute(text(
          "SELECT provider FROM owner ORDER BY id LIMIT 1"
        )).scalar_one_or_none()
  try:
    global_settings = json.loads(
      (Path(os.environ.get("DATA_DIR", "/data"))
       / "shared" / "agent-settings.json").read_text(encoding="utf-8")
    )
  except (OSError, TypeError, ValueError):
    global_settings = {}
  global_model = (
    global_settings.get("model") if isinstance(global_settings, dict) else None
  )
  global_model_provider = model_provider(global_model)
  if (
    owner_provider in provider_ids
    and isinstance(global_model, str)
    and global_model.strip()
    and global_model_provider in {None, owner_provider}
  ):
    selected_models[owner_provider] = global_model.strip()

  optional_columns = [
    name for name in (
      "deleted_at", "created_by_app_id", "activity_at", "updated_at",
      "created_at",
    ) if name in columns
  ]
  select_columns = [
    "id", "provider", "messages", "agent_settings_json", *optional_columns,
  ]
  source_where = " WHERE deleted_at IS NULL" if "deleted_at" in columns else ""
  order_columns = [
    name for name in ("activity_at", "updated_at", "created_at")
    if name in columns
  ]
  if len(order_columns) > 1:
    source_order = " ORDER BY COALESCE(" + ", ".join(order_columns) + ") DESC"
  elif order_columns:
    source_order = f" ORDER BY {order_columns[0]} DESC"
  else:
    source_order = " ORDER BY id DESC"

  with eng.begin() as conn:
    rows = conn.execute(text(
      "SELECT " + ", ".join(select_columns) + " FROM chats"
      + source_where + source_order
    )).mappings().all()

    # Fill any provider the shared file did not cover from the latest explicit
    # owner chat. Unknown ids remain valid evidence unless they are visibly a
    # model from the other supported provider.
    for row in rows:
      provider = row["provider"]
      if provider not in provider_ids or provider in selected_models:
        continue
      if (
        "created_by_app_id" in columns
        and row.get("created_by_app_id") is not None
      ):
        continue
      settings = decoded_json(row["agent_settings_json"])
      if settings is invalid_json or not isinstance(settings, dict):
        continue
      model = settings.get("model")
      classified = model_provider(model)
      if (
        isinstance(model, str)
        and model.strip()
        and classified in {None, provider}
      ):
        selected_models[provider] = model.strip()

    update_settings = text(
      "UPDATE chats SET agent_settings_json = :settings WHERE id = :chat_id"
    ).bindparams(bindparam("settings", type_=SAJSON))
    for row in rows:
      provider = row["provider"]
      selected_model = selected_models.get(provider)
      if selected_model is None:
        continue
      settings = decoded_json(row["agent_settings_json"])
      if settings is invalid_json:
        # A malformed JSON value is partner data, not an empty settings object.
        continue
      if settings is None:
        settings = {}
      if not isinstance(settings, dict):
        continue
      model = settings.get("model")
      if isinstance(model, str) and model.strip():
        continue
      messages = decoded_json(row["messages"])
      if messages is invalid_json or not isinstance(messages, list) or not any(
        isinstance(message, dict) and message.get("role") == "assistant"
        for message in messages
      ):
        continue
      migrated_settings = dict(settings)
      migrated_settings["model"] = selected_model
      conn.execute(update_settings, {
        "settings": migrated_settings,
        "chat_id": row["id"],
      })


def _pin_all_active_chat_models(eng) -> None:
  """Pin every active non-draft chat to a same-provider model.

  Migration 0019 repaired established conversations with assistant history.
  Other programmatic and app-owned chats could still have escaped creation
  without a model, which now makes their unattended start fail closed. Repair
  those rows without changing provider identity. A genuinely untouched shell
  draft remains lazy so it can inherit the owner's latest picker choice when
  its first turn is admitted, even if another pane changed that choice after
  the empty row was materialized.

  This is a frozen migration: model classification/defaults and the untouched
  draft predicate are copied here and must not drift with live runtime helpers
  after publication.
  """
  from sqlalchemy import JSON as SAJSON, bindparam, inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if "chats" not in tables:
    return
  columns = {column["name"] for column in inspector.get_columns("chats")}
  required = {"id", "title", "provider", "messages", "agent_settings_json"}
  if not required.issubset(columns):
    return

  invalid_json = object()

  def decoded(value):
    if isinstance(value, str):
      try:
        return json.loads(value)
      except (TypeError, ValueError):
        return invalid_json
    return value

  def model_provider(model):
    if not isinstance(model, str) or not model.strip():
      return None
    normalized = model.strip()
    if normalized.endswith("[1m]"):
      normalized = normalized[:-4]
    if normalized.startswith("claude-"):
      return "claude"
    if normalized.startswith("gpt-"):
      return "codex"
    if normalized in {"spark", "inkling"}:
      return "mobius"
    return None

  def compatible_model(model, provider):
    if not isinstance(model, str) or not model.strip():
      return None
    normalized = model.strip()
    if normalized.endswith("[1m]"):
      normalized = normalized[:-4]
    classified = model_provider(normalized)
    return normalized if classified in {None, provider} else None

  defaults = {
    "claude": "claude-opus-4-8",
    "codex": "gpt-5.6-sol",
    "mobius": "inkling",
  }
  provider_ids = set(defaults)
  try:
    global_settings = json.loads(
      (Path(os.environ.get("DATA_DIR", "/data"))
       / "shared" / "agent-settings.json").read_text(encoding="utf-8")
    )
  except (OSError, TypeError, ValueError):
    global_settings = {}
  if not isinstance(global_settings, dict):
    global_settings = {}

  owner_provider = None
  if "owner" in tables:
    owner_columns = {column["name"] for column in inspector.get_columns("owner")}
    if "provider" in owner_columns:
      with eng.connect() as conn:
        owner_provider = conn.execute(text(
          "SELECT provider FROM owner ORDER BY id LIMIT 1"
        )).scalar_one_or_none()
  global_model = global_settings.get("model")
  global_provider = model_provider(global_model)
  if global_provider is None:
    stored_provider = global_settings.get("provider")
    if stored_provider in provider_ids:
      global_provider = stored_provider
    elif owner_provider in provider_ids:
      global_provider = owner_provider
  global_model = compatible_model(global_model, global_provider)

  optional_columns = [name for name in (
    "deleted_at", "created_by_app_id", "project_id", "pending_messages",
    "has_messages", "live_assistant", "active_assistant_message_id",
    "pending_question_id", "session_id", "system_prompt_snapshot_id",
    "activity_at", "updated_at", "created_at",
  ) if name in columns]
  order_columns = [
    name for name in ("activity_at", "updated_at", "created_at") if name in columns
  ]
  if len(order_columns) > 1:
    order_sql = " ORDER BY COALESCE(" + ", ".join(order_columns) + ") DESC"
  elif order_columns:
    order_sql = f" ORDER BY {order_columns[0]} DESC"
  else:
    order_sql = " ORDER BY id DESC"

  with eng.begin() as conn:
    select_columns = [
      "id", "title", "provider", "messages", "agent_settings_json",
      *optional_columns,
    ]
    rows = conn.execute(text(
      "SELECT " + ", ".join(select_columns) + " FROM chats" + order_sql
    )).mappings().all()

    selected_models = {}
    if global_provider in provider_ids and global_model is not None:
      selected_models[global_provider] = global_model
    # The latest explicit same-provider chat is the strongest evidence for a
    # provider not represented by the current global picker choice.
    for row in rows:
      if "deleted_at" in columns and row.get("deleted_at") is not None:
        continue
      provider = row["provider"]
      if provider not in provider_ids or provider in selected_models:
        continue
      settings = decoded(row["agent_settings_json"])
      if not isinstance(settings, dict):
        continue
      candidate = compatible_model(settings.get("model"), provider)
      if candidate is not None:
        selected_models[provider] = candidate
    for provider, model in defaults.items():
      selected_models.setdefault(provider, model)

    update_settings = text(
      "UPDATE chats SET agent_settings_json = :settings WHERE id = :chat_id"
    ).bindparams(bindparam("settings", type_=SAJSON))

    has_runs = "chat_runs" in tables
    usage_rows_by_chat = {}
    run_chat_ids = set()
    if has_runs:
      run_columns = {
        column["name"] for column in inspector.get_columns("chat_runs")
      }
      if "chat_id" in run_columns:
        run_chat_ids = set(conn.execute(text(
          "SELECT DISTINCT chat_id FROM chat_runs"
        )).scalars().all())
      if {
        "chat_id", "usage_json", "status", "id",
      }.issubset(run_columns):
        if {"ended_at", "started_at"}.issubset(run_columns):
          usage_order = (
            " ORDER BY chat_id, COALESCE(ended_at, started_at) DESC, id DESC"
          )
        else:
          usage_order = " ORDER BY chat_id, id DESC"
        usage_rows = conn.execute(text(
          "SELECT chat_id, usage_json FROM chat_runs "
          "WHERE status = 'completed'" + usage_order
        )).mappings().all()
        for usage_row in usage_rows:
          usage_rows_by_chat.setdefault(
            usage_row["chat_id"], []
          ).append(usage_row["usage_json"])
    session_link_chat_ids = set()
    if "chat_session_links" in tables:
      link_columns = {
        column["name"] for column in inspector.get_columns("chat_session_links")
      }
      if "chat_id" in link_columns:
        session_link_chat_ids = set(conn.execute(text(
          "SELECT DISTINCT chat_id FROM chat_session_links"
        )).scalars().all())

    def actual_model_for(row):
      for raw_usage in usage_rows_by_chat.get(row["id"], []):
        usage = decoded(raw_usage)
        if not isinstance(usage, dict):
          continue
        by_model = usage.get("provider_model_usage")
        if not isinstance(by_model, dict):
          continue
        candidates = []
        for raw_model, totals in by_model.items():
          candidate = compatible_model(raw_model, row["provider"])
          if candidate is None:
            continue
          totals = totals if isinstance(totals, dict) else {}
          weight = sum(
            int(totals.get(key) or 0)
            for key in (
              "inputTokens", "outputTokens", "cacheReadInputTokens",
              "cacheCreationInputTokens",
            )
          )
          candidates.append((weight, candidate))
        if candidates:
          return max(candidates)[1]
      return None

    def is_untouched_owner_draft(row, settings, messages):
      """Whether this row may still inherit a future owner picker choice."""
      if row["title"] != "New chat":
        return False
      if "created_by_app_id" in columns and row.get("created_by_app_id") is not None:
        return False
      if "project_id" in columns and row.get("project_id") is not None:
        return False
      if messages is invalid_json or not isinstance(messages, list) or messages:
        return False
      pending = decoded(row.get("pending_messages"))
      if "pending_messages" in columns and (
        pending is invalid_json or not isinstance(pending, list) or pending
      ):
        return False
      if "has_messages" in columns and bool(row.get("has_messages")):
        return False
      for column in (
        "live_assistant", "active_assistant_message_id",
        "pending_question_id", "session_id", "system_prompt_snapshot_id",
      ):
        if column in columns and row.get(column) is not None:
          return False
      if row["id"] in run_chat_ids or row["id"] in session_link_chat_ids:
        return False
      # Picker effort can be chosen before a model. All other settings mark an
      # app/internal/runtime-owned row rather than an untouched shell draft.
      if set(settings) - {"effort", "effort_by_provider"}:
        return False
      return True

    for row in rows:
      if "deleted_at" in columns and row.get("deleted_at") is not None:
        continue
      settings = decoded(row["agent_settings_json"])
      if settings is invalid_json or (settings is not None and not isinstance(settings, dict)):
        continue
      settings = dict(settings or {})
      if isinstance(settings.get("model"), str) and settings["model"].strip():
        continue
      messages = decoded(row["messages"])
      if is_untouched_owner_draft(row, settings, messages):
        continue

      provider = row["provider"]
      chosen = actual_model_for(row)
      if chosen is None:
        chosen = selected_models.get(provider) or defaults.get(provider)
      if chosen is None:
        continue
      settings["model"] = chosen
      conn.execute(update_settings, {
        "settings": settings, "chat_id": row["id"],
      })


def _repair_post_explicit_active_chat_models(eng) -> None:
  """Pin model-less rows left by deployments that kept owner drafts lazy.

  Some installations applied the first active-model migration while ordinary
  shell chat creation still allowed any number of empty rows to defer their
  model choice. Repair those gaps without moving a chat to another provider or
  disturbing its queued/session state. The only nullable exception is one
  genuinely untouched first-install owner chat when no model has ever been
  selected.

  This is a frozen migration: provider classification, defaults, and the
  first-install predicate are deliberately self-contained.
  """
  from sqlalchemy import JSON as SAJSON, bindparam, inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if "chats" not in tables:
    return
  columns = {column["name"] for column in inspector.get_columns("chats")}
  required = {"id", "provider", "messages", "agent_settings_json"}
  if not required.issubset(columns):
    return

  invalid_json = object()

  def decoded(value):
    if isinstance(value, str):
      try:
        return json.loads(value)
      except (TypeError, ValueError):
        return invalid_json
    return value

  def model_provider(model):
    if not isinstance(model, str) or not model.strip():
      return None
    normalized = model.strip()
    if normalized.endswith("[1m]"):
      normalized = normalized[:-4]
    if normalized.startswith("claude-"):
      return "claude"
    if normalized.startswith("gpt-"):
      return "codex"
    if normalized in {"spark", "inkling"}:
      return "mobius"
    return None

  def compatible_model(model, provider):
    if not isinstance(model, str) or not model.strip():
      return None
    normalized = model.strip()
    if normalized.endswith("[1m]"):
      normalized = normalized[:-4]
    classified = model_provider(normalized)
    return normalized if classified in {None, provider} else None

  defaults = {
    "claude": "claude-opus-4-8",
    "codex": "gpt-5.6-sol",
    "mobius": "inkling",
  }
  provider_ids = set(defaults)
  try:
    global_settings = json.loads(
      (Path(os.environ.get("DATA_DIR", "/data"))
       / "shared" / "agent-settings.json").read_text(encoding="utf-8")
    )
  except (OSError, TypeError, ValueError):
    global_settings = {}
  if not isinstance(global_settings, dict):
    global_settings = {}

  owner_provider = None
  if "owner" in tables:
    owner_columns = {column["name"] for column in inspector.get_columns("owner")}
    if "provider" in owner_columns:
      with eng.connect() as conn:
        owner_provider = conn.execute(text(
          "SELECT provider FROM owner ORDER BY id LIMIT 1"
        )).scalar_one_or_none()
  global_model = global_settings.get("model")
  global_provider = model_provider(global_model)
  if global_provider is None:
    stored_provider = global_settings.get("provider")
    if stored_provider in provider_ids:
      global_provider = stored_provider
    elif owner_provider in provider_ids:
      global_provider = owner_provider
  global_model = compatible_model(global_model, global_provider)

  optional_columns = [name for name in (
    "deleted_at", "created_by_app_id", "project_id", "pending_messages",
    "has_messages", "live_assistant", "active_assistant_message_id",
    "pending_question_id", "session_id", "system_prompt_snapshot_id",
    "activity_at", "updated_at", "created_at",
  ) if name in columns]
  order_columns = [
    name for name in ("activity_at", "updated_at", "created_at")
    if name in columns
  ]
  if len(order_columns) > 1:
    order_sql = " ORDER BY COALESCE(" + ", ".join(order_columns) + ") DESC"
  elif order_columns:
    order_sql = f" ORDER BY {order_columns[0]} DESC"
  else:
    order_sql = " ORDER BY id DESC"

  with eng.begin() as conn:
    select_columns = [
      "id", "provider", "messages", "agent_settings_json", *optional_columns,
    ]
    rows = conn.execute(text(
      "SELECT " + ", ".join(select_columns) + " FROM chats" + order_sql
    )).mappings().all()
    total_chat_count = len(rows)

    selected_models = {}
    if global_provider in provider_ids and global_model is not None:
      selected_models[global_provider] = global_model
    for row in rows:
      if "deleted_at" in columns and row.get("deleted_at") is not None:
        continue
      provider = row["provider"]
      if provider not in provider_ids or provider in selected_models:
        continue
      settings = decoded(row["agent_settings_json"])
      if not isinstance(settings, dict):
        continue
      candidate = compatible_model(settings.get("model"), provider)
      if candidate is not None:
        selected_models[provider] = candidate
    for provider, model in defaults.items():
      selected_models.setdefault(provider, model)

    run_chat_ids = set()
    usage_rows_by_chat = {}
    if "chat_runs" in tables:
      run_columns = {
        column["name"] for column in inspector.get_columns("chat_runs")
      }
      if "chat_id" in run_columns:
        run_chat_ids = set(conn.execute(text(
          "SELECT DISTINCT chat_id FROM chat_runs"
        )).scalars().all())
      if {
        "chat_id", "usage_json", "status", "id",
      }.issubset(run_columns):
        if {"ended_at", "started_at"}.issubset(run_columns):
          usage_order = (
            " ORDER BY chat_id, COALESCE(ended_at, started_at) DESC, id DESC"
          )
        else:
          usage_order = " ORDER BY chat_id, id DESC"
        usage_rows = conn.execute(text(
          "SELECT chat_id, usage_json FROM chat_runs "
          "WHERE status = 'completed'" + usage_order
        )).mappings().all()
        for usage_row in usage_rows:
          usage_rows_by_chat.setdefault(
            usage_row["chat_id"], []
          ).append(usage_row["usage_json"])

    session_link_chat_ids = set()
    if "chat_session_links" in tables:
      link_columns = {
        column["name"]
        for column in inspector.get_columns("chat_session_links")
      }
      if "chat_id" in link_columns:
        session_link_chat_ids = set(conn.execute(text(
          "SELECT DISTINCT chat_id FROM chat_session_links"
        )).scalars().all())

    def token_weight(totals):
      weight = 0
      for key in (
        "inputTokens", "outputTokens", "cacheReadInputTokens",
        "cacheCreationInputTokens",
      ):
        try:
          weight += int(totals.get(key) or 0)
        except (TypeError, ValueError):
          continue
      return weight

    def actual_model_for(row):
      for raw_usage in usage_rows_by_chat.get(row["id"], []):
        usage = decoded(raw_usage)
        if not isinstance(usage, dict):
          continue
        by_model = usage.get("provider_model_usage")
        if not isinstance(by_model, dict):
          continue
        candidates = []
        for raw_model, totals in by_model.items():
          candidate = compatible_model(raw_model, row["provider"])
          if candidate is None:
            continue
          totals = totals if isinstance(totals, dict) else {}
          candidates.append((token_weight(totals), candidate))
        if candidates:
          return max(candidates)[1]
      return None

    def genuine_first_install(row, settings, messages):
      if total_chat_count != 1 or global_model is not None:
        return False
      if "deleted_at" in columns and row.get("deleted_at") is not None:
        return False
      if "created_by_app_id" in columns and row.get("created_by_app_id") is not None:
        return False
      if "project_id" in columns and row.get("project_id") is not None:
        return False
      if messages is invalid_json or not isinstance(messages, list) or messages:
        return False
      pending = decoded(row.get("pending_messages"))
      if "pending_messages" in columns and (
        pending is invalid_json or not isinstance(pending, list) or pending
      ):
        return False
      if "has_messages" in columns and bool(row.get("has_messages")):
        return False
      for column in (
        "live_assistant", "active_assistant_message_id",
        "pending_question_id", "session_id", "system_prompt_snapshot_id",
      ):
        if column in columns and row.get(column) is not None:
          return False
      if row["id"] in run_chat_ids or row["id"] in session_link_chat_ids:
        return False
      return not (set(settings) - {"effort", "effort_by_provider"})

    update_settings = text(
      "UPDATE chats SET agent_settings_json = :settings WHERE id = :chat_id"
    ).bindparams(bindparam("settings", type_=SAJSON))
    for row in rows:
      if "deleted_at" in columns and row.get("deleted_at") is not None:
        continue
      settings = decoded(row["agent_settings_json"])
      if settings is invalid_json or (
        settings is not None and not isinstance(settings, dict)
      ):
        continue
      settings = dict(settings or {})
      if isinstance(settings.get("model"), str) and settings["model"].strip():
        continue
      messages = decoded(row["messages"])
      if genuine_first_install(row, settings, messages):
        continue
      provider = row["provider"]
      chosen = actual_model_for(row)
      if chosen is None:
        chosen = selected_models.get(provider) or defaults.get(provider)
      if chosen is None:
        continue
      settings["model"] = chosen
      conn.execute(update_settings, {
        "settings": settings, "chat_id": row["id"],
      })


def _add_shared_app_retention(eng) -> None:
  """Make shared app removal reversible on existing installations."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "shared_app_instances" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("shared_app_instances")}
  with eng.begin() as conn:
    if "deleted_at" not in columns:
      conn.execute(text(
        "ALTER TABLE shared_app_instances ADD COLUMN deleted_at DATETIME NULL"
      ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_shared_app_instances_deleted_at "
      "ON shared_app_instances (deleted_at)"
    ))


def _migrate_shared_app_state_files(eng) -> None:
  """Move prototype JSON blobs into the path-based shared storage namespace."""
  import re
  import tempfile
  from sqlalchemy import (
    JSON as SAJSON,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    bindparam,
    inspect as sa_inspect,
    text,
  )

  inspector = sa_inspect(eng)
  if "shared_app_instances" not in inspector.get_table_names():
    return

  # Keep the published migration independent of today's ORM. A minimal parent
  # declaration resolves the foreign key without asking SQLAlchemy to create or
  # reinterpret the already-deployed shared_app_instances table.
  metadata = MetaData()
  Table(
    "shared_app_instances", metadata,
    Column("id", String(64), primary_key=True),
  )
  changes = Table(
    "shared_app_changes", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column(
      "instance_id",
      String(64),
      ForeignKey("shared_app_instances.id", ondelete="CASCADE"),
      nullable=False,
    ),
    Column("kind", String(16), nullable=False),
    Column("path", String(200), nullable=False),
    Column("version", String(128), nullable=True),
    Column("actor_key", String(72), nullable=False),
    Column("display_name", String(256), nullable=False),
    Column("created_at", DateTime, nullable=False),
  )
  changes.create(bind=eng, checkfirst=True)
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_shared_app_changes_instance_id "
      "ON shared_app_changes (instance_id)"
    ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_shared_app_changes_created_at "
      "ON shared_app_changes (created_at)"
    ))

  safe_path = re.compile(r"^[\w._/@+ -]+$")

  def owned_snapshot_root(instance_id: str, snapshot_path: str) -> Path | None:
    data_root = Path(os.environ.get("DATA_DIR", "/data")).resolve()
    instances_root = data_root / "shared" / "app-instances"
    expected = instances_root / str(instance_id)
    stored = Path(snapshot_path)
    lexical = stored if stored.is_absolute() else data_root / stored
    try:
      if lexical.absolute() != (expected / "build").absolute():
        return None
      instances_root.resolve().relative_to(data_root)
    except (OSError, ValueError):
      return None
    return expected

  def validate_state_path(path: str) -> str:
    if (
      not path or len(path) > 200 or path.startswith("/") or "\\" in path
      or ".." in Path(path).parts or not safe_path.fullmatch(path)
    ):
      raise RuntimeError("shared app state has an invalid data path")
    return path

  def atomic_write(file_path: Path, content: bytes) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
      dir=file_path.parent, prefix=f".{file_path.name}.", suffix=".tmp",
    )
    try:
      with os.fdopen(fd, "wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
      os.chmod(temporary, 0o644)
      os.replace(temporary, file_path)
    except BaseException:
      try:
        os.unlink(temporary)
      except OSError:
        pass
      raise

  # Fresh installations use path storage directly and never create the
  # prototype blob columns. Existing installations keep this one-way data
  # migration, but the compatibility shape is not part of normal runtime.
  columns = {column["name"] for column in inspector.get_columns("shared_app_instances")}
  if not {"state_json", "revision"}.issubset(columns):
    return

  clear = text(
    "UPDATE shared_app_instances SET state_json = :empty, revision = 0 WHERE id = :id"
  ).bindparams(bindparam("empty", type_=SAJSON))
  with eng.begin() as conn:
    rows = conn.execute(text(
      "SELECT id, snapshot_path, state_json FROM shared_app_instances"
    )).mappings().all()
    for row in rows:
      values = row["state_json"]
      if isinstance(values, str):
        values = json.loads(values)
      if not isinstance(values, dict) or not values:
        continue
      root = owned_snapshot_root(str(row["id"]), str(row["snapshot_path"]))
      if root is None:
        raise RuntimeError("shared app state has an invalid snapshot path")
      for path, value in values.items():
        validate_state_path(str(path))
        atomic_write(
          root / "data" / Path(str(path)),
          json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        )
      conn.execute(clear, {"empty": {}, "id": row["id"]})


def _add_project_artifact_drawer_state(eng) -> None:
  """Track built-result opens without treating navigation as a content edit."""
  from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    MetaData,
    String,
    Table,
    inspect as sa_inspect,
  )

  if "projects" not in sa_inspect(eng).get_table_names():
    return
  metadata = MetaData()
  Table("projects", metadata, Column("id", String(64), primary_key=True))
  drawer_state = Table(
    "project_artifact_drawer_state", metadata,
    Column(
      "project_id",
      String(64),
      ForeignKey("projects.id", ondelete="CASCADE"),
      primary_key=True,
    ),
    Column("artifact_id", String(64), primary_key=True),
    Column("last_opened_at", DateTime, nullable=False),
  )
  drawer_state.create(bind=eng, checkfirst=True)


def _add_attached_delegation_work(eng) -> None:
  """Make delegated startup recoverable and source-chat work explicit."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "delegations" not in inspector.get_table_names():
    return
  columns = {
    column["name"] for column in inspector.get_columns("delegations")
  }
  with eng.begin() as conn:
    additions = {
      "startup_prompt": "TEXT NULL",
      "source_work_id": "VARCHAR(64) NULL",
      "source_work_intent": "VARCHAR(32) NULL",
      "source_work_context_app_id": "INTEGER NULL",
      "source_work_envelope": "JSON NULL",
      "source_work_status": "VARCHAR(32) NULL",
      "source_work_result": "TEXT NULL",
      "source_work_active_chat_id": "VARCHAR(64) NULL",
    }
    for name, declaration in additions.items():
      if name not in columns:
        conn.execute(text(
          f"ALTER TABLE delegations ADD COLUMN {name} {declaration}"
        ))
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS ix_delegations_source_work_id "
      "ON delegations (source_work_id)"
    ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_delegations_source_work_context_app_id "
      "ON delegations (source_work_context_app_id)"
    ))
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS "
      "ix_delegations_source_work_active_chat_id "
      "ON delegations (source_work_active_chat_id)"
    ))


def _backfill_chat_app_artifacts(eng) -> None:
  """Lift the last known chat/app build and its acknowledgement cursor."""
  from sqlalchemy import inspect as sa_inspect, text

  tables = set(sa_inspect(eng).get_table_names())
  if not {"apps", "chats", "chat_app_artifacts"}.issubset(tables):
    return
  preview_join = (
    "LEFT JOIN app_preview_state p ON p.app_id = a.id"
    if "app_preview_state" in tables else ""
  )
  preview_projection = "p.seen_updated_at" if preview_join else "NULL"

  def same_instant(left, right) -> bool:
    if left is None or right is None:
      return False
    def parsed(value):
      if isinstance(value, datetime):
        current = value
      else:
        current = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
      if current.tzinfo is not None:
        current = current.astimezone(UTC).replace(tzinfo=None)
      return current
    return parsed(left) == parsed(right)

  with eng.begin() as conn:
    rows = conn.execute(text(
      f"SELECT a.chat_id, a.id AS app_id, a.updated_at, {preview_projection} "
      "AS preview_seen_at "
      "FROM apps a JOIN chats c ON c.id = a.chat_id "
      f"{preview_join} "
      "WHERE a.chat_id IS NOT NULL"
    )).mappings().all()
    for row in rows:
      seen_at = (
        row["updated_at"]
        if same_instant(row["preview_seen_at"], row["updated_at"])
        else None
      )
      conn.execute(text(
        "INSERT INTO chat_app_artifacts "
        "(chat_id, app_id, touched_at, seen_at) "
        "SELECT :chat_id, :app_id, :touched_at, :seen_at "
        "WHERE NOT EXISTS ("
        "SELECT 1 FROM chat_app_artifacts "
        "WHERE chat_id = :chat_id AND app_id = :app_id"
        ")"
      ), {
        "chat_id": row["chat_id"],
        "app_id": row["app_id"],
        "touched_at": row["updated_at"],
        "seen_at": seen_at,
      })


def _repair_chat_run_goal_identity_index(eng) -> None:
  """Converge the Goal lookup index without rewriting historical identity."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chat_runs")}
  if "goal_id" not in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_chat_runs_goal_id ON chat_runs (goal_id)"
    ))


def _migrate_project_agent_messages(eng) -> None:
  """Copy the project-only mailbox into the provider-neutral room ledger.

  The legacy table stays in place as a recovery compatibility surface for an
  older baked backend. New code writes only the generalized table; id-based
  insertion makes this migration safe to retry before its ledger row commits.
  """
  from sqlalchemy import inspect as sa_inspect, text

  # Published migrations cannot import the mutable ORM: the table definition
  # that upgrades an old checkout must remain the same even as current models
  # evolve. These declarations mirror the initial coordination-room schema and
  # use SQL understood by both supported databases.
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS agent_coordination_messages ("
      "id VARCHAR(64) NOT NULL PRIMARY KEY, "
      "room_kind VARCHAR(16) NOT NULL, "
      "room_id VARCHAR(64) NOT NULL, "
      "from_chat_id VARCHAR(64) NOT NULL REFERENCES chats(id), "
      "from_run_id VARCHAR(64) NULL, "
      "to_chat_id VARCHAR(64) NULL REFERENCES chats(id), "
      "kind VARCHAR(16) NOT NULL DEFAULT 'note', "
      "body TEXT NOT NULL, "
      "created_at TIMESTAMP NOT NULL"
      ")"
    ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_agent_coordination_room_created "
      "ON agent_coordination_messages "
      "(room_kind, room_id, created_at, id)"
    ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS "
      "ix_agent_coordination_messages_from_chat_id "
      "ON agent_coordination_messages (from_chat_id)"
    ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS "
      "ix_agent_coordination_messages_to_chat_id "
      "ON agent_coordination_messages (to_chat_id)"
    ))
  inspector = sa_inspect(eng)
  if "project_agent_messages" not in inspector.get_table_names():
    return
  columns = {
    column["name"]
    for column in inspector.get_columns("project_agent_messages")
  }
  required = {
    "id", "project_id", "from_chat_id", "to_chat_id", "body", "created_at",
  }
  if not required.issubset(columns):
    return
  with eng.begin() as conn:
    conn.execute(text(
      "INSERT INTO agent_coordination_messages "
      "(id, room_kind, room_id, from_chat_id, from_run_id, to_chat_id, kind, "
      "body, created_at) "
      "SELECT legacy.id, 'project', legacy.project_id, legacy.from_chat_id, "
      "NULL, legacy.to_chat_id, 'note', legacy.body, legacy.created_at "
      "FROM project_agent_messages AS legacy "
      "WHERE NOT EXISTS ("
      "SELECT 1 FROM agent_coordination_messages AS current "
      "WHERE current.id = legacy.id"
      ")"
    ))


def _add_agent_coordination_send_identity(eng) -> None:
  """Add stable multi-recipient send identity without rewriting old mail."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "agent_coordination_messages" not in inspector.get_table_names():
    return
  columns = {
    column["name"]
    for column in inspector.get_columns("agent_coordination_messages")
  }
  if "send_id" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE agent_coordination_messages "
        "ADD COLUMN send_id VARCHAR(64) NULL"
      ))
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS "
      "ix_agent_coordination_messages_send_id "
      "ON agent_coordination_messages (send_id)"
    ))
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS "
      "uq_agent_coordination_run_send_target "
      "ON agent_coordination_messages (from_run_id, send_id, to_chat_id)"
    ))


def _add_agent_coordination_send_target(eng) -> None:
  """Make direct and broadcast retry identity enforceable under concurrency."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "agent_coordination_messages" not in inspector.get_table_names():
    return
  columns = {
    column["name"]
    for column in inspector.get_columns("agent_coordination_messages")
  }
  if "send_target_key" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE agent_coordination_messages "
        "ADD COLUMN send_target_key VARCHAR(64) NULL"
      ))
  with eng.begin() as conn:
    conn.execute(text(
      "DROP INDEX IF EXISTS uq_agent_coordination_run_send_target"
    ))
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS "
      "uq_agent_coordination_run_send_target "
      "ON agent_coordination_messages "
      "(from_run_id, send_id, send_target_key)"
    ))


def _add_agent_coordination_delivery(eng) -> None:
  """Persist peer delivery intent independently from semantic message kind."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "agent_coordination_messages" not in inspector.get_table_names():
    return
  columns = {
    column["name"]
    for column in inspector.get_columns("agent_coordination_messages")
  }
  if "delivery" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE agent_coordination_messages "
        "ADD COLUMN delivery VARCHAR(16) NOT NULL DEFAULT 'next_turn'"
      ))


def _add_peer_context_delivery_cursor(eng) -> None:
  """Persist the exact peer inbox boundary admitted to each provider turn."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chat_runs")}
  with eng.begin() as conn:
    if "peer_message_through_created_at" not in columns:
      conn.execute(text(
        "ALTER TABLE chat_runs "
        "ADD COLUMN peer_message_through_created_at DATETIME NULL"
      ))
    if "peer_message_through_id" not in columns:
      conn.execute(text(
        "ALTER TABLE chat_runs "
        "ADD COLUMN peer_message_through_id VARCHAR(64) NULL"
      ))
    if "peer_message_delivery_pending" not in columns:
      conn.execute(text(
        "ALTER TABLE chat_runs "
        "ADD COLUMN peer_message_delivery_pending BOOLEAN NULL"
      ))


def _add_chat_wait_condition_owner(eng) -> None:
  """Persist the executor named by each observable command wait."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_waits" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chat_waits")}
  if "condition_owner" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE chat_waits ADD COLUMN condition_owner VARCHAR(200) NULL"
    ))


def _make_agent_work_claim_history_durable(eng) -> None:
  """Release tombstoned owners and preserve claim history after chat purge.

  Exact-action completion is an idempotency fact owned by the workspace, not
  by the chat that performed it. SQLite cannot alter a foreign key in place,
  so rebuild the two small coordination tables while preserving every row.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if "agent_work_claims" not in tables:
    return

  with eng.begin() as conn:
    conn.execute(text(
      "UPDATE agent_work_claims SET "
      "released_at = COALESCE(released_at, CURRENT_TIMESTAMP), "
      "updated_at = CURRENT_TIMESTAMP, "
      "outcome = COALESCE(outcome, "
      "'Owning chat was deleted before this action completed.'), "
      "revision = revision + 1 "
      "WHERE completed_at IS NULL AND released_at IS NULL "
      "AND owner_chat_id IN (SELECT id FROM chats WHERE deleted_at IS NOT NULL)"
    ))

  foreign_keys = inspector.get_foreign_keys("agent_work_claims")
  owner_chat_fk = next((
    item for item in foreign_keys
    if item.get("constrained_columns") == ["owner_chat_id"]
  ), None)
  columns = {
    column["name"]: column
    for column in inspector.get_columns("agent_work_claims")
  }
  already_current = (
    columns.get("owner_chat_id", {}).get("nullable") is True
    and owner_chat_fk is not None
    and str(owner_chat_fk.get("options", {}).get("ondelete", "")).upper()
    == "SET NULL"
  )
  if already_current:
    return

  if eng.dialect.name == "sqlite":
    raw = eng.raw_connection()
    try:
      cursor = raw.cursor()
      cursor.execute("PRAGMA foreign_keys=OFF")
      cursor.execute("BEGIN IMMEDIATE")
      has_interests = "agent_work_interests" in tables
      if has_interests:
        cursor.execute(
          "ALTER TABLE agent_work_interests "
          "RENAME TO agent_work_interests__pre_0039"
        )
      cursor.execute(
        "ALTER TABLE agent_work_claims "
        "RENAME TO agent_work_claims__pre_0039"
      )
      cursor.execute(
        "CREATE TABLE agent_work_claims ("
        "id VARCHAR(64) NOT NULL PRIMARY KEY, "
        "owner_id INTEGER NOT NULL, "
        "work_key VARCHAR(256) NOT NULL, summary VARCHAR(500) NOT NULL, "
        "owner_chat_id VARCHAR(64) NULL, "
        "owner_run_id VARCHAR(64) NOT NULL, owner_goal_id VARCHAR(64) NULL, "
        "previous_owner_chat_id VARCHAR(64) NULL, "
        "takeover_reason VARCHAR(1000) NULL, "
        "revision INTEGER NOT NULL DEFAULT '1', "
        "notification_revision INTEGER NOT NULL DEFAULT '1', "
        "claimed_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, "
        "released_at DATETIME NULL, completed_at DATETIME NULL, "
        "outcome VARCHAR(1000) NULL, "
        "CONSTRAINT uq_agent_work_claim_key UNIQUE (owner_id, work_key), "
        "FOREIGN KEY(owner_id) REFERENCES owner(id) ON DELETE CASCADE, "
        "FOREIGN KEY(owner_chat_id) REFERENCES chats(id) ON DELETE SET NULL"
        ")"
      )
      cursor.execute(
        "INSERT INTO agent_work_claims SELECT * "
        "FROM agent_work_claims__pre_0039"
      )
      if has_interests:
        cursor.execute(
          "CREATE TABLE agent_work_interests ("
          "id VARCHAR(64) NOT NULL PRIMARY KEY, "
          "claim_id VARCHAR(64) NOT NULL, chat_id VARCHAR(64) NOT NULL, "
          "goal_id VARCHAR(64) NOT NULL, created_at DATETIME NOT NULL, "
          "resolved_at DATETIME NULL, "
          "CONSTRAINT uq_agent_work_interest_goal "
          "UNIQUE (claim_id, chat_id, goal_id), "
          "FOREIGN KEY(claim_id) REFERENCES agent_work_claims(id) ON DELETE CASCADE, "
          "FOREIGN KEY(chat_id) REFERENCES chats(id) ON DELETE CASCADE)"
        )
        cursor.execute(
          "INSERT INTO agent_work_interests SELECT * "
          "FROM agent_work_interests__pre_0039"
        )
        cursor.execute("DROP TABLE agent_work_interests__pre_0039")
      cursor.execute("DROP TABLE agent_work_claims__pre_0039")
      cursor.execute(
        "CREATE INDEX ix_agent_work_claims_owner_id "
        "ON agent_work_claims (owner_id)"
      )
      cursor.execute(
        "CREATE INDEX ix_agent_work_claims_owner_chat_id "
        "ON agent_work_claims (owner_chat_id)"
      )
      cursor.execute(
        "CREATE INDEX ix_agent_work_claims_owner_goal_id "
        "ON agent_work_claims (owner_goal_id)"
      )
      if has_interests:
        cursor.execute(
          "CREATE INDEX ix_agent_work_interests_claim_id "
          "ON agent_work_interests (claim_id)"
        )
        cursor.execute(
          "CREATE INDEX ix_agent_work_interests_chat_id "
          "ON agent_work_interests (chat_id)"
        )
        cursor.execute(
          "CREATE INDEX ix_agent_work_interests_goal_id "
          "ON agent_work_interests (goal_id)"
        )
      raw.commit()
      cursor.execute("PRAGMA foreign_keys=ON")
      cursor.close()
    except Exception:
      raw.rollback()
      raise
    finally:
      raw.close()
    return

  if owner_chat_fk and owner_chat_fk.get("name"):
    with eng.begin() as conn:
      conn.execute(text(
        f"ALTER TABLE agent_work_claims DROP CONSTRAINT "
        f"{owner_chat_fk['name']}"
      ))
      conn.execute(text(
        "ALTER TABLE agent_work_claims ALTER COLUMN owner_chat_id DROP NOT NULL"
      ))
      conn.execute(text(
        "ALTER TABLE agent_work_claims ADD FOREIGN KEY (owner_chat_id) "
        "REFERENCES chats(id) ON DELETE SET NULL"
      ))


def _add_provider_execution_admission(eng) -> None:
  """Keep legacy execution unknown; only new runs can prove non-admission."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chat_runs")}
  if "provider_execution_admitted" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE chat_runs ADD COLUMN provider_execution_admitted BOOLEAN NULL"
      ))


def _add_app_runtime_revision(eng) -> None:
  """Separate accepted runtime bytes from source-only Git revision identity."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "apps" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("apps")}
  if "runtime_revision" not in columns:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN runtime_revision VARCHAR(64) NULL"))


def _link_app_project_runtime(eng):
  """Retire duplicate app previews without deleting source, outputs or history."""
  from sqlalchemy import inspect as sa_inspect, text

  if "projects" not in sa_inspect(eng).get_table_names():
    return
  with eng.begin() as conn:
    rows = conn.execute(text(
      "SELECT id, template_snapshot_json, artifacts_json FROM projects"
    )).all()
    for project_id, raw_template, raw_artifacts in rows:
      try:
        template = json.loads(raw_template) if isinstance(raw_template, str) else raw_template
        artifacts = json.loads(raw_artifacts) if isinstance(raw_artifacts, str) else raw_artifacts
      except (TypeError, ValueError):
        # Preserve malformed agent-authored metadata rather than blocking startup.
        continue
      if not isinstance(template, dict):
        continue
      imported = template.get("imported_from")
      if not isinstance(imported, dict) or imported.get("kind") != "app" or imported.get("management") != "linked":
        continue
      entries = artifacts if isinstance(artifacts, list) else []
      retired = [entry["id"] for entry in entries
                 if isinstance(entry, dict) and entry.get("builder") == "app" and isinstance(entry.get("id"), str)]
      remaining = [entry for entry in entries
                   if not isinstance(entry, dict) or entry.get("builder") != "app"]
      template = dict(template)
      template["previews"] = []
      previous = template.get("retired_app_previews")
      previous = [value for value in previous if isinstance(value, str)] if isinstance(previous, list) else []
      template["retired_app_previews"] = list(dict.fromkeys([*previous, *retired]))
      template["guidance"] = (
        "This Project edits the installed app's existing source folder, not a copy. "
        "Saving source never updates the running app. The owner's explicit Build & update app "
        "action uses the ordinary app apply workflow; a failed build keeps the last working app. "
        "Open the installed app for its real runtime, theme and data; do not create a duplicate "
        "App Creation or standalone app preview. Collaborators edit the same linked files, "
        "but project membership does not grant app runtime, private data or update authority."
      )
      conn.execute(text(
        "UPDATE projects SET template_snapshot_json = :template, artifacts_json = :artifacts WHERE id = :id"
      ), {"id": project_id, "template": json.dumps(template), "artifacts": json.dumps(remaining)})


def _separate_chat_live_assistants(eng):
  """Move live bytes off SQLite's historical overflow row without losing a turn."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS chat_live_assistants ("
      "chat_id VARCHAR(64) PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE, "
      "snapshot JSON NULL)"
    ))
    if "live_assistant" not in {
      column["name"] for column in inspector.get_columns("chats")
    }:
      return
    # Old workers are drained before migration. Copy with SQL, not Python, so
    # upgrade memory does not scale with chat history or all live snapshots.
    # A retry after a completed migration sees no old column and does nothing.
    conflicts = conn.execute(text(
      "SELECT c.id FROM chats c JOIN chat_live_assistants s ON s.chat_id = c.id "
      "WHERE c.live_assistant IS NOT NULL AND "
      "(s.snapshot IS NULL OR CAST(s.snapshot AS TEXT) <> CAST(c.live_assistant AS TEXT)) "
      "LIMIT 1"
    )).first()
    if conflicts is not None:
      raise RuntimeError("Conflicting live snapshot during chat migration; both copies preserved")
    conn.execute(text(
      "INSERT INTO chat_live_assistants (chat_id, snapshot) "
      "SELECT id, live_assistant FROM chats "
      "WHERE live_assistant IS NOT NULL "
      "AND NOT EXISTS (SELECT 1 FROM chat_live_assistants s WHERE s.chat_id = chats.id)"
    ))
    conn.execute(text("ALTER TABLE chats DROP COLUMN live_assistant"))

def _add_typed_platform_activation_waits(eng) -> None:
  """Add the payload and declaring identities owned by typed activation waits."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_waits" not in inspector.get_table_names():
    return
  columns = {column["name"]: column for column in inspector.get_columns("chat_waits")}
  statements = []
  if "condition_json" not in columns:
    statements.append("ALTER TABLE chat_waits ADD COLUMN condition_json JSON NULL")
  if "root_run_id" not in columns:
    statements.append("ALTER TABLE chat_waits ADD COLUMN root_run_id VARCHAR(64) NULL")
  if "goal_id" not in columns:
    statements.append("ALTER TABLE chat_waits ADD COLUMN goal_id VARCHAR(64) NULL")
  if "linked_question_id" not in columns:
    statements.append("ALTER TABLE chat_waits ADD COLUMN linked_question_id VARCHAR(64) NULL")
  if "action_approved_at" not in columns:
    statements.append("ALTER TABLE chat_waits ADD COLUMN action_approved_at TIMESTAMP NULL")
  kind_length = getattr(columns.get("kind", {}).get("type"), "length", None)
  if eng.dialect.name == "postgresql" and kind_length is not None and kind_length < 32:
    statements.append(
      "ALTER TABLE chat_waits ALTER COLUMN kind TYPE VARCHAR(32)"
    )
  if statements:
    with eng.begin() as conn:
      for statement in statements:
        conn.execute(text(statement))
  index_names = {
    index["name"] for index in sa_inspect(eng).get_indexes("chat_waits")
  }
  indexes = {
    "ix_chat_waits_root_run_id": "root_run_id",
    "ix_chat_waits_goal_id": "goal_id",
    "ix_chat_waits_linked_question_id": "linked_question_id",
  }
  with eng.begin() as conn:
    for name, column in indexes.items():
      if name not in index_names:
        unique = "UNIQUE " if column == "linked_question_id" else ""
        conn.execute(text(
          f"CREATE {unique}INDEX {name} ON chat_waits ({column})"
        ))


def _add_chat_run_activity_delivery(eng):
  """Retain exact non-transcript activity delivered to each provider run."""
  from sqlalchemy import inspect as sa_inspect, text

  if "chat_runs" not in sa_inspect(eng).get_table_names():
    return
  columns = {
    column["name"] for column in sa_inspect(eng).get_columns("chat_runs")
  }
  if "activity_delivery_json" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE chat_runs ADD COLUMN activity_delivery_json JSON NULL"
    ))


def _add_chat_activity_positions(eng):
  """Add nullable, exact-chat activity display evidence without guessing history."""
  from sqlalchemy import text

  with eng.begin() as conn:
    conn.execute(text("""
      CREATE TABLE IF NOT EXISTS chat_activity_positions (
        chat_id VARCHAR(64) NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
        event_id VARCHAR(128) NOT NULL,
        position JSON NULL,
        PRIMARY KEY (chat_id, event_id)
      )
    """))


def _add_delegation_result_incorporation(eng):
  """Add nullable proof without guessing acceptance from historical latches."""
  from sqlalchemy import inspect as sa_inspect, text

  if "delegations" not in sa_inspect(eng).get_table_names():
    return
  columns = {
    column["name"] for column in sa_inspect(eng).get_columns("delegations")
  }
  if "result_incorporated_at" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE delegations "
      "ADD COLUMN result_incorporated_at DATETIME NULL"
    ))


def _add_autopilot_blocked_at(eng):
  """Distinguish new automatic blockers without guessing old pause intent."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "contribution_autopilot" not in inspector.get_table_names():
    return
  columns = {
    column["name"] for column in inspector.get_columns("contribution_autopilot")
  }
  if "blocked_at" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE contribution_autopilot ADD COLUMN blocked_at DATETIME NULL"
      ))


def _rename_chat_run_update_stream(eng):
  """Give the generic run cursor a platform-domain name, preserving its IDs."""
  from sqlalchemy import inspect as sa_inspect, text

  tables = set(sa_inspect(eng).get_table_names())
  if "chat_run_updates" in tables or "agent_lifecycle_run_updates" not in tables:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE agent_lifecycle_run_updates RENAME TO chat_run_updates"
    ))


def _legacy_project_json(value, fallback):
  """Decode one JSON column without depending on the current ORM."""
  if isinstance(value, str):
    try:
      value = json.loads(value)
    except (TypeError, ValueError):
      return fallback
  return value


def _legacy_project_snapshot(app: dict) -> dict:
  """Freeze the installed provider declaration into a current Project."""
  templates = _legacy_project_json(app.get("project_templates_json"), [])
  template = next(
    (value for value in templates if isinstance(value, dict)), {}
  ) if isinstance(templates, list) else {}
  template_id = str(template.get("id") or app["slug"])
  files = template.get("files")
  return {
    "key": f"{app['slug']}:{template_id}",
    "id": template_id,
    "kind": str(template.get("kind") or ""),
    "name": str(template.get("name") or app["name"]),
    "description": str(template.get("description") or app.get("description") or ""),
    "guidance": str(template.get("guidance") or ""),
    "skills": [str(value) for value in template.get("skills") or []],
    "dependencies": [str(value) for value in template.get("dependencies") or []],
    "previews": [
      {
        "id": str(value.get("id") or "preview"),
        "name": str(value.get("name") or "Preview"),
        "kind": str(value.get("kind") or "html"),
        "path": str(value.get("path") or ""),
      }
      for value in template.get("previews") or [] if isinstance(value, dict)
    ],
    "actions": [
      {
        "id": str(value.get("id") or "action"),
        "name": str(value.get("name") or "Run"),
        "prompt": str(value.get("prompt") or ""),
      }
      for value in template.get("actions") or [] if isinstance(value, dict)
    ],
    "artifact_types": [
      {
        "id": str(value.get("id") or "artifact"),
        "name": str(value.get("name") or "Artifact"),
        "extensions": [str(item) for item in value.get("extensions") or []],
        "preview": str(value.get("preview") or "html"),
        "script": str(value.get("script") or ""),
        "output": str(value.get("output") or "{source}"),
      }
      for value in template.get("artifact_types") or [] if isinstance(value, dict)
    ],
    "files": dict(files) if isinstance(files, dict) else {},
    "source_app_id": int(app["id"]),
    "source_app_name": str(app["name"]),
    "source_app_version": str(app.get("version") or ""),
  }


def _legacy_project_artifacts(snapshot: dict, root: Path, now: datetime) -> list[dict]:
  """Lift valid legacy previews without calling today's builder helpers."""
  import stat

  artifacts = []
  seen = set()
  artifact_types = snapshot.get("artifact_types") or []
  for preview in snapshot.get("previews") or []:
    kind = str(preview.get("kind") or "").lower()
    output_path = str(preview.get("path") or "").lstrip("/")
    if not output_path:
      continue
    if kind == "pdf":
      source = str(Path(output_path).with_suffix(".tex"))
    elif kind in ("html", "website"):
      source, kind = output_path, "html"
    else:
      continue
    source_path = Path(source)
    if (
      not source or source_path.is_absolute() or "\\" in source
      or any(part in ("", ".", "..") for part in source_path.parts)
    ):
      continue
    try:
      source_mode = (root / source_path).stat().st_mode
    except FileNotFoundError:
      continue
    except OSError as exc:
      raise RuntimeError(
        f"legacy Project source is unreadable: {root / source_path}"
      ) from exc
    if not stat.S_ISREG(source_mode):
      continue
    extension = source_path.suffix.lower().lstrip(".")
    artifact_type = next((
      value for value in artifact_types
      if isinstance(value, dict)
      and extension in (value.get("extensions") or [])
      and value.get("preview") == kind
      and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(value.get("id") or ""))
    ), None)
    if artifact_type is None:
      continue
    raw_id = str(preview.get("id") or preview.get("name") or artifact_type["id"])
    artifact_id = re.sub(r"[^a-z0-9_-]+", "-", raw_id.lower()).strip("-_")[:64]
    if not artifact_id or artifact_id in seen:
      continue
    seen.add(artifact_id)
    output = str(artifact_type.get("output") or "{source}")
    output = output.replace("{source}", source).replace("{stem}", source_path.stem)
    output_candidate = Path(output)
    if (
      not output or output_candidate.is_absolute() or "\\" in output
      or any(part in ("", ".", "..") for part in output_candidate.parts)
    ):
      output = source
    artifacts.append({
      "id": artifact_id,
      "name": str(preview.get("name") or artifact_id),
      "builder": str(artifact_type["id"]),
      "source": source,
      "output_rel": f"artifacts/{artifact_id}/output/{output}",
      "preview": artifact_type.get("preview"),
      "type_name": artifact_type.get("name"),
      "status": "idle",
      "updated_at": now.isoformat(),
      "duration_ms": None,
      "log_rel": f"artifacts/{artifact_id}/build.log",
    })
  return artifacts


def _materialize_legacy_projects(eng):
  """Materialize legacy builder roots, then retire their runtime marker.

  The filesystem is preflighted completely before database mutation. Missing or
  unreadable declared workspaces fail the migration so a later boot can retry;
  existing deleted Projects remain recoverable but never acquire a live chat.
  """
  import stat
  from sqlalchemy import JSON as SAJSON, bindparam, inspect as sa_inspect, text

  def path_kind(path: Path) -> str:
    try:
      mode = path.lstat().st_mode
    except FileNotFoundError:
      return "missing"
    if stat.S_ISLNK(mode):
      return "symlink"
    if stat.S_ISDIR(mode):
      return "directory"
    if stat.S_ISREG(mode):
      return "file"
    return "other"

  def read_json(path: Path, *, missing=None):
    try:
      raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
      return missing
    except OSError as exc:
      raise RuntimeError(f"legacy Project metadata is unreadable: {path}") from exc
    try:
      return json.loads(raw)
    except (TypeError, ValueError) as exc:
      raise RuntimeError(f"legacy Project metadata is invalid: {path}") from exc

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if not {"apps", "projects", "chats"}.issubset(tables):
    return
  app_columns = {column["name"] for column in inspector.get_columns("apps")}
  if not {"id", "name", "slug"}.issubset(app_columns):
    return
  optional = [
    name for name in (
      "description", "version", "project_templates_json",
    ) if name in app_columns
  ]
  project_columns = {
    column["name"] for column in inspector.get_columns("projects")
  }
  data_root = Path(os.environ.get("DATA_DIR", "/data")).resolve()
  valid_id = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
  now = datetime.now(UTC).replace(tzinfo=None)

  with eng.connect() as conn:
    app_rows = conn.execute(text(
      "SELECT " + ", ".join(["id", "name", "slug", *optional])
      + " FROM apps WHERE slug IN ('latex', 'webstudio') ORDER BY id"
    )).mappings().all()
    current_rows = conn.execute(text(
      "SELECT id, root_path, deleted_at FROM projects"
    )).mappings().all()

  roots = {}
  ids = {}
  for row in current_rows:
    stored = Path(str(row["root_path"]))
    resolved = (stored if stored.is_absolute() else data_root / stored).resolve()
    identity = (str(row["id"]), row["deleted_at"] is None)
    roots[resolved] = identity
    ids[str(row["id"])] = resolved

  prepared = []
  for raw_app in app_rows:
    app = dict(raw_app)
    storage_path = data_root / "apps" / str(app["id"])
    storage_kind = path_kind(storage_path)
    if storage_kind == "missing":
      continue
    if storage_kind != "directory":
      raise RuntimeError(
        f"legacy Project storage must be a real directory: {storage_path}"
      )
    storage = storage_path.resolve()
    try:
      storage.relative_to(data_root)
    except ValueError as exc:
      raise RuntimeError(
        f"legacy Project storage escapes the data directory: {storage_path}"
      ) from exc

    raw_metadata = read_json(storage / "projects.json", missing=None)
    if raw_metadata is None:
      metadata = {}
    elif not isinstance(raw_metadata, list):
      raise RuntimeError(
        f"legacy Project metadata must be a list: {storage / 'projects.json'}"
      )
    else:
      metadata = {
        str(row["id"]): str(row.get("name") or row["id"])
        for row in raw_metadata
        if isinstance(row, dict) and valid_id.fullmatch(str(row.get("id") or ""))
      }

    candidates = set(metadata)
    files_kind = path_kind(storage / "files")
    if files_kind == "directory":
      candidates.add("default")
    elif files_kind not in ("missing",):
      raise RuntimeError(
        f"legacy Project files must be a real directory: {storage / 'files'}"
      )
    projects_dir = storage / "projects"
    projects_kind = path_kind(projects_dir)
    if projects_kind == "directory":
      for child in projects_dir.iterdir():
        child_kind = path_kind(child)
        if child_kind == "symlink":
          raise RuntimeError(f"legacy Project directory may not be a symlink: {child}")
        if child_kind == "directory" and valid_id.fullmatch(child.name):
          candidates.add(child.name)
    elif projects_kind not in ("missing",):
      raise RuntimeError(
        f"legacy Projects root must be a real directory: {projects_dir}"
      )

    snapshot = _legacy_project_snapshot(app)
    for legacy_id in sorted(candidates, key=lambda value: (value != "default", value)):
      base = storage if legacy_id == "default" else projects_dir / legacy_id
      root_path = base / "files"
      if path_kind(root_path) != "directory":
        raise RuntimeError(f"declared legacy Project root is unavailable: {root_path}")
      root = root_path.resolve()
      try:
        root.relative_to(storage)
      except ValueError as exc:
        raise RuntimeError(f"legacy Project root escapes app storage: {root_path}") from exc

      deterministic_id = str(uuid.uuid5(
        uuid.NAMESPACE_URL, f"mobius:legacy-project:{app['id']}:{legacy_id}",
      ))
      existing = roots.get(root)
      conflicting_root = ids.get(deterministic_id)
      if existing is None and conflicting_root is not None and conflicting_root != root:
        raise RuntimeError(
          f"legacy Project id {deterministic_id} already owns another root"
        )
      project_id, project_active = existing or (deterministic_id, True)
      chat_id = None
      if project_active:
        chat_value = read_json(base / "chat_id.json", missing=None)
        if chat_value is not None and not isinstance(chat_value, dict):
          raise RuntimeError(
            f"legacy Project chat metadata is invalid: {base / 'chat_id.json'}"
          )
        chat_id = chat_value.get("id") if isinstance(chat_value, dict) else None
        if chat_id is not None and not isinstance(chat_id, str):
          raise RuntimeError(f"legacy Project chat id is invalid: {base / 'chat_id.json'}")
      display_name = str(metadata.get(legacy_id) or (
        "Default project" if legacy_id == "default"
        else legacy_id.replace("-", " ").title()
      )).strip()[:256] or "Untitled project"
      artifacts = (
        _legacy_project_artifacts(snapshot, root, now)
        if existing is None else []
      )
      prepared.append({
        "app": app,
        "root": root,
        "snapshot": snapshot,
        "project_id": project_id,
        "project_active": project_active,
        "insert": existing is None,
        "chat_id": chat_id,
        "display_name": display_name,
        "artifacts": artifacts,
      })
      if existing is None:
        roots[root] = (project_id, True)
        ids[project_id] = root

  insert_project = text(
    "INSERT INTO projects "
    "(id, name, project_type, root_path, chat_id, source_app_id, "
    "template_snapshot_json, artifacts_json, deleted_at, created_at, updated_at) "
    "VALUES (:id, :name, :project_type, :root_path, NULL, :source_app_id, "
    ":template, :artifacts, NULL, :created_at, :updated_at)"
  ).bindparams(
    bindparam("template", type_=SAJSON),
    bindparam("artifacts", type_=SAJSON),
  )
  with eng.begin() as conn:
    for item in prepared:
      if item["insert"]:
        conn.execute(insert_project, {
          "id": item["project_id"],
          "name": item["display_name"],
          "project_type": item["snapshot"]["key"],
          "root_path": item["root"].relative_to(data_root).as_posix(),
          "source_app_id": int(item["app"]["id"]),
          "template": item["snapshot"],
          "artifacts": item["artifacts"] or None,
          "created_at": now,
          "updated_at": now,
        })
      if item["project_active"] and item["chat_id"]:
        conn.execute(text(
          "UPDATE chats SET project_id = :project_id "
          "WHERE id = :chat_id AND deleted_at IS NULL AND project_id IS NULL "
          "AND NOT EXISTS (SELECT 1 FROM projects WHERE chat_id = :chat_id)"
        ), {"project_id": item["project_id"], "chat_id": item["chat_id"]})

    if "legacy_source_json" in project_columns:
      conn.execute(text("ALTER TABLE projects DROP COLUMN legacy_source_json"))


def _normalize_compatibility_cutover_data(eng):
  """Rewrite retained notification links into their current durable shape."""
  from sqlalchemy import MetaData, Table, inspect as sa_inspect, select, update
  from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

  def current_target(value):
    if not isinstance(value, str):
      return value
    parsed = urlsplit(value)
    absolute = parsed.scheme in ("http", "https") and bool(parsed.netloc)
    if not absolute and (parsed.scheme or parsed.netloc or not value.startswith("/")):
      return value
    path = parsed.path
    query = list(parse_qsl(parsed.query, keep_blank_values=True))
    replacement = None
    if path.startswith("/app/") and path[5:] and all(
      character in "0123456789" for character in path[5:]
    ):
      replacement = [("app", path[5:])]
    elif (
      path.startswith("/chat/")
      and path[6:]
      and all(
        character in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        for character in path[6:]
      )
    ):
      replacement = [("chat", path[6:])]
    elif path in ("/shell", "/shell/"):
      replacement = [
        (key, "pages" if key == "app" and item == "artifacts" else item)
        for key, item in query
      ]
      if replacement == query and path == "/shell/":
        return value
    if replacement is not None:
      return urlunsplit((
        parsed.scheme,
        parsed.netloc,
        "/shell/",
        urlencode(replacement),
        parsed.fragment,
      ))
    return value

  tables = set(sa_inspect(eng).get_table_names())
  if "notifications" in tables:
    notification_columns = {
      column["name"]
      for column in sa_inspect(eng).get_columns("notifications")
    }
  else:
    notification_columns = set()
  if {"id", "target", "actions"}.issubset(notification_columns):
    notifications = Table("notifications", MetaData(), autoload_with=eng)
    with eng.begin() as conn:
      rows = conn.execute(select(
        notifications.c.id, notifications.c.target, notifications.c.actions,
      )).mappings().all()
      for row in rows:
        target = current_target(row["target"])
        actions = row["actions"]
        if isinstance(actions, list):
          actions = [
            ({**item, "target": current_target(item.get("target"))}
             if isinstance(item, dict) and "target" in item else item)
            for item in actions
          ]
        if target != row["target"] or actions != row["actions"]:
          conn.execute(
            update(notifications).where(notifications.c.id == row["id"]).values(
              target=target, actions=actions,
            )
          )



def _rename_retired_app_identities(eng):
  """Rename retained app rows through the configured SQLAlchemy database."""
  import os
  from pathlib import Path
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "apps" not in set(inspector.get_table_names()):
    return
  columns = {column["name"] for column in inspector.get_columns("apps")}
  if not {"id", "slug", "name", "source_dir"}.issubset(columns):
    return
  root = Path(os.environ.get("DATA_DIR", "/data")) / "apps"
  with eng.begin() as conn:
    for old, new, name in (
      ("mind", "memory", "Memory"),
      ("dreaming", "reflection", "Reflection"),
    ):
      old_row = conn.execute(text(
        "SELECT id, source_dir FROM apps WHERE slug = :slug"
      ), {"slug": old}).mappings().first()
      new_row = conn.execute(text(
        "SELECT id, source_dir FROM apps WHERE slug = :slug"
      ), {"slug": new}).mappings().first()
      current_dir = str(root / new)
      if old_row is not None and new_row is not None:
        raise RuntimeError(
          f"app identity conflict: both {old!r} and {new!r} exist"
        )
      if old_row is not None:
        conn.execute(text(
          "UPDATE apps SET slug = :new, name = :name, source_dir = :source_dir "
          "WHERE id = :app_id"
        ), {
          "new": new,
          "name": name,
          "source_dir": current_dir,
          "app_id": old_row["id"],
        })
      elif new_row is not None:
        source_dir = str(new_row["source_dir"] or "").rstrip("/")
        if source_dir.endswith("/" + old):
          conn.execute(text(
            "UPDATE apps SET source_dir = :source_dir WHERE id = :app_id"
          ), {"source_dir": current_dir, "app_id": new_row["id"]})
    remaining = conn.execute(text(
      "SELECT slug FROM apps WHERE slug IN (:mind, :dreaming)"
    ), {"mind": "mind", "dreaming": "dreaming"}).scalars().all()
    if remaining:
      raise RuntimeError(
        "retired app identities remain: " + ", ".join(sorted(remaining))
      )


def _migrate_model_selection_ids(eng):
  """Rewrite obsolete platform model IDs in durable active selections.

  Historical execution attribution is deliberately outside this migration.
  Unknown IDs and malformed JSON remain byte-for-byte untouched so provider
  additions and owner data never get mistaken for platform compatibility.
  """
  import json
  import os
  import tempfile
  from pathlib import Path
  from sqlalchemy import JSON as SAJSON, bindparam, inspect as sa_inspect, text

  replacements = {
    "claude-opus-4-5-20251001": "claude-opus-4-5-20251101",
    "claude-sonnet-4-5-20251001": "claude-sonnet-4-5-20250929",
    "claude-opus-4-6-20251015": "claude-opus-4-6",
    "claude-opus-4-7-20251215": "claude-opus-4-7",
    "claude-sonnet-4-7-20251215": "claude-sonnet-4-6",
  }

  def replacement(value):
    return replacements.get(value, value) if isinstance(value, str) else value

  def mapping(value):
    if isinstance(value, str):
      try:
        value = json.loads(value)
      except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  columns = {
    table: {column["name"] for column in inspector.get_columns(table)}
    for table in ("owner", "chats", "delegations")
    if table in tables
  }

  with eng.begin() as conn:
    if {"id", "model_prefs_json"}.issubset(columns.get("owner", set())):
      update_owner = text(
        "UPDATE owner SET model_prefs_json = :payload WHERE id = :row_id"
      ).bindparams(bindparam("payload", type_=SAJSON))
      for row in conn.execute(text(
        "SELECT id, model_prefs_json FROM owner "
        "WHERE model_prefs_json IS NOT NULL"
      )).mappings():
        prefs = mapping(row["model_prefs_json"])
        hidden = prefs.get("hidden_ids") if prefs is not None else None
        if not isinstance(hidden, list) or not all(
          isinstance(item, str) for item in hidden
        ):
          continue
        next_hidden = []
        origins: dict[str, list[str]] = {}
        for original in hidden:
          item = replacement(original)
          previous_origins = origins.get(item, [])
          collision_was_introduced = (
            original != item
            or any(previous != item for previous in previous_origins)
          )
          if not previous_origins or not collision_was_introduced:
            next_hidden.append(item)
          origins.setdefault(item, []).append(original)
        if next_hidden != hidden:
          conn.execute(update_owner, {
            "payload": {**prefs, "hidden_ids": next_hidden},
            "row_id": row["id"],
          })

    if {"id", "agent_settings_json"}.issubset(columns.get("chats", set())):
      update_chat = text(
        "UPDATE chats SET agent_settings_json = :payload WHERE id = :row_id"
      ).bindparams(bindparam("payload", type_=SAJSON))
      for row in conn.execute(text(
        "SELECT id, agent_settings_json FROM chats "
        "WHERE agent_settings_json IS NOT NULL"
      )).mappings():
        settings = mapping(row["agent_settings_json"])
        if settings is None:
          continue
        old_model = settings.get("model")
        new_model = replacement(old_model)
        if new_model != old_model:
          conn.execute(update_chat, {
            "payload": {**settings, "model": new_model},
            "row_id": row["id"],
          })

    if {"id", "model"}.issubset(columns.get("delegations", set())):
      for row in conn.execute(text(
        "SELECT id, model FROM delegations WHERE model IS NOT NULL"
      )).mappings():
        new_model = replacement(row["model"])
        if new_model != row["model"]:
          conn.execute(text(
            "UPDATE delegations SET model = :model WHERE id = :row_id"
          ), {"model": new_model, "row_id": row["id"]})

  settings_path = (
    Path(os.environ.get("DATA_DIR", "/data"))
    / "shared" / "agent-settings.json"
  )
  try:
    raw_settings = settings_path.read_text(encoding="utf-8")
    settings = json.loads(raw_settings)
  except FileNotFoundError:
    return
  except (json.JSONDecodeError, UnicodeError):
    return
  if not isinstance(settings, dict):
    return

  next_settings = dict(settings)
  changed = False
  old_model = settings.get("model")
  new_model = replacement(old_model)
  if new_model != old_model:
    next_settings["model"] = new_model
    changed = True

  background = settings.get("background_agents")
  if (
    isinstance(background, dict)
    and isinstance(background.get("providers"), list)
  ):
    next_providers = []
    providers_changed = False
    for provider in background["providers"]:
      if not isinstance(provider, dict):
        next_providers.append(provider)
        continue
      old_model = provider.get("model")
      new_model = replacement(old_model)
      if new_model == old_model:
        next_providers.append(provider)
        continue
      next_providers.append({**provider, "model": new_model})
      providers_changed = True
    if providers_changed:
      next_settings["background_agents"] = {
        **background, "providers": next_providers,
      }
      changed = True

  if not changed:
    return

  mode = settings_path.stat().st_mode & 0o777
  fd, temporary = tempfile.mkstemp(
    dir=settings_path.parent, prefix=".agent-settings.", text=True,
  )
  try:
    os.fchmod(fd, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
      handle.write(json.dumps(next_settings, indent=2) + "\n")
      handle.flush()
      os.fsync(handle.fileno())
    os.replace(temporary, settings_path)
    directory_fd = os.open(settings_path.parent, os.O_RDONLY)
    try:
      os.fsync(directory_fd)
    finally:
      os.close(directory_fd)
  finally:
    try:
      os.unlink(temporary)
    except FileNotFoundError:
      pass




def _advance_app_capability_contract_schema_6(eng):
  """Promote already-normalized app contracts to the current schema."""
  from sqlalchemy import JSON as SAJSON, bindparam, inspect as sa_inspect, text

  if "apps" not in set(sa_inspect(eng).get_table_names()):
    return
  columns = {column["name"] for column in sa_inspect(eng).get_columns("apps")}
  if "capability_contract" not in columns:
    return
  with eng.begin() as conn:
    rows = conn.execute(text(
      "SELECT id, capability_contract FROM apps "
      "WHERE capability_contract IS NOT NULL"
    )).fetchall()
    update_contract = text(
      "UPDATE apps SET capability_contract = :contract WHERE id = :app_id"
    ).bindparams(bindparam("contract", type_=SAJSON))
    for app_id, value in rows:
      if isinstance(value, str):
        try:
          value = json.loads(value)
        except (TypeError, ValueError):
          continue
      if not isinstance(value, dict) or value.get("schema") != 5:
        continue
      conn.execute(update_contract, {
        "contract": {**value, "schema": 6},
        "app_id": app_id,
      })


def _make_project_artifacts_declarative(eng):
  """Freeze historical Project guesses into data, then retire copy semantics.

  Before this cutover, template previews named only an output path and transport
  kind. Runtime code guessed the source and builder from those fields, and the
  shell guessed missing artifact presentation fields from builder names and file
  extensions. This migration makes those historical choices explicit in each
  retained snapshot/registry row.

  Early Add-to-Projects copied source into an independent Project and recorded
  ``imported_from`` without a management mode. Those roots remain ordinary
  Projects; only the behavior-bearing source alias is removed. Explicit
  ``management=linked`` records are current and remain unchanged.
  """
  from pathlib import Path
  from sqlalchemy import MetaData, Table, inspect as sa_inspect, select, update

  if "projects" not in set(sa_inspect(eng).get_table_names()):
    return
  columns = {
    column["name"] for column in sa_inspect(eng).get_columns("projects")
  }
  if not {"id", "template_snapshot_json", "artifacts_json"}.issubset(columns):
    return

  # Frozen definitions reproduce the old platform-owned inference exactly.
  # They are migration data, not a runtime registry.
  historical_types = {
    "app": {
      "name": "App", "extensions": ("jsx", "tsx"),
      "preview": "html", "script": None, "output": "index.html",
    },
    "website": {
      "name": "Website", "extensions": ("html", "htm"),
      "preview": "html", "script": "project-builder.sh", "output": "{source}",
    },
    "latex": {
      "name": "PDF", "extensions": ("tex",),
      "preview": "pdf", "script": "project-builder.sh", "output": "{stem}.pdf",
    },
  }

  def decoded(value, fallback):
    if isinstance(value, str):
      try:
        value = json.loads(value)
      except (TypeError, ValueError):
        return fallback
    return value

  def declared_types(template):
    result = {}
    for value in template.get("artifact_types") or []:
      if not isinstance(value, dict):
        continue
      type_id = value.get("id")
      extensions = value.get("extensions")
      if not isinstance(type_id, str) or not isinstance(extensions, list):
        continue
      result[type_id] = {
        "name": value.get("name"),
        "extensions": tuple(
          extension for extension in extensions if isinstance(extension, str)
        ),
        "preview": value.get("preview"),
        "script": value.get("script"),
        "output": value.get("output"),
      }
    return result

  def confined_output(output, source):
    if not isinstance(output, str) or not output:
      return None
    source_path = Path(source.lstrip("/"))
    rendered = output.replace("{source}", source_path.as_posix()).replace(
      "{stem}", source_path.stem,
    )
    candidate = Path(rendered)
    if (
      candidate.is_absolute() or "\\" in rendered
      or any(part in ("", ".", "..") for part in candidate.parts)
    ):
      return None
    return candidate.as_posix()

  def inferred_preview(preview, types):
    if not isinstance(preview, dict):
      return preview
    if (
      isinstance(preview.get("source"), str) and preview.get("source")
      and isinstance(preview.get("builder"), str) and preview.get("builder")
    ):
      return {
        key: value for key, value in preview.items()
        if key not in {"kind", "path"}
      }
    kind = str(preview.get("kind") or "").lower()
    old_path = str(preview.get("path") or "").lstrip("/")
    if not old_path:
      return preview
    if kind == "pdf":
      source = Path(old_path).with_suffix(".tex").as_posix()
    elif kind in ("html", "website"):
      source = old_path
      kind = "html"
    else:
      return preview
    extension = Path(source).suffix.lower().lstrip(".")
    builder = next((
      type_id for type_id, value in types.items()
      if extension in value["extensions"] and value.get("preview") == kind
    ), None)
    if builder is None:
      builder = next((
        type_id for type_id, value in historical_types.items()
        if extension in value["extensions"] and value["preview"] == kind
      ), None)
    if builder is None:
      return preview
    current = {
      key: value for key, value in preview.items() if key not in {"kind", "path"}
    }
    current.update({"source": source, "builder": builder})
    return current

  def explicit_artifact(entry, types):
    if not isinstance(entry, dict):
      return entry
    artifact_id = entry.get("id")
    if not isinstance(artifact_id, str) or not artifact_id:
      return entry
    current = dict(entry)
    builder = str(current.get("builder") or "")
    source = str(current.get("source") or "")
    artifact_type = types.get(builder) or historical_types.get(builder)
    if not isinstance(current.get("type_name"), str) or not current["type_name"]:
      current["type_name"] = (
        artifact_type.get("name") if artifact_type else None
      ) or "Artifact"
    if current.get("preview") not in ("html", "pdf", "image"):
      current["preview"] = (
        artifact_type.get("preview") if artifact_type else None
      ) or ("pdf" if builder == "latex" else "html")
    if not isinstance(current.get("output_rel"), str) or not current["output_rel"]:
      rendered = confined_output(
        artifact_type.get("output") if artifact_type else None, source,
      )
      if rendered is None:
        rendered = (
          Path(source).with_suffix(".pdf").name
          if builder == "latex" else source.lstrip("/")
        )
      if rendered:
        current["output_rel"] = f"artifacts/{artifact_id}/output/{rendered}"
    if not isinstance(current.get("log_rel"), str) or not current["log_rel"]:
      current["log_rel"] = f"artifacts/{artifact_id}/build.log"
    return current

  projects = Table("projects", MetaData(), autoload_with=eng)
  with eng.begin() as conn:
    rows = conn.execute(select(
      projects.c.id,
      projects.c.template_snapshot_json,
      projects.c.artifacts_json,
    )).mappings().all()
    for row in rows:
      template = decoded(row["template_snapshot_json"], None)
      artifacts = decoded(row["artifacts_json"], None)
      if not isinstance(template, dict):
        continue
      current_template = dict(template)
      imported = current_template.get("imported_from")
      if isinstance(imported, dict) and imported.get("management") != "linked":
        current_template.pop("imported_from", None)
      types = declared_types(current_template)
      previews = current_template.get("previews")
      if isinstance(previews, list):
        current_template["previews"] = [
          inferred_preview(preview, types) for preview in previews
        ]
      required_builders = {
        preview.get("builder")
        for preview in current_template.get("previews") or []
        if isinstance(preview, dict)
      }
      if isinstance(artifacts, list):
        required_builders.update(
          entry.get("builder") for entry in artifacts if isinstance(entry, dict)
        )
      missing_types = [
        builder for builder in ("website", "latex")
        if builder in required_builders and builder not in types
      ]
      if missing_types:
        declared = [
          dict(value) for value in current_template.get("artifact_types") or []
          if isinstance(value, dict)
        ]
        for builder in missing_types:
          frozen = historical_types[builder]
          declared.append({
            "id": builder,
            "name": frozen["name"],
            "extensions": list(frozen["extensions"]),
            "preview": frozen["preview"],
            "script": frozen["script"],
            "output": frozen["output"],
          })
        current_template["artifact_types"] = declared
        types = declared_types(current_template)
      current_artifacts = (
        [explicit_artifact(entry, types) for entry in artifacts]
        if isinstance(artifacts, list) else artifacts
      )
      if current_template != template or current_artifacts != artifacts:
        conn.execute(
          update(projects).where(projects.c.id == row["id"]).values(
            template_snapshot_json=current_template,
            artifacts_json=current_artifacts,
          )
        )


def _detach_retired_gauntlet_history(eng):
  """Keep Gauntlet history inert after its execution cutover has committed.

  Non-empty history is safe to detach only when the retired runtime's atomic
  marker proves its writer-owned Chat, Delegation, and ChatRun state was made
  terminal before generic recovery. An installation that skipped that build
  must stop here rather than revive obsolete work.
  """
  from sqlalchemy import inspect as sa_inspect, text

  tables = set(sa_inspect(eng).get_table_names())
  history_tables = [
    table for table in ("gauntlet_tasks", "gauntlet_runs")
    if table in tables
  ]
  if not history_tables:
    return

  with eng.connect() as conn:
    has_history = any(
      conn.execute(text(f'SELECT 1 FROM "{table}" LIMIT 1')).first()
      is not None
      for table in history_tables
    )
    cutover_complete = (
      "gauntlet_target_mutex" in tables
      and conn.execute(text(
        "SELECT 1 FROM gauntlet_target_mutex WHERE id = -1"
      )).first() is not None
    )
  if has_history and not cutover_complete:
    raise RuntimeError(
      "Gauntlet history is not retired; boot the prerequisite Gauntlet "
      "cutover build containing 'retire legacy Gauntlet execution' before "
      "retrying this upgrade"
    )

  if eng.dialect.name == "sqlite":
    raw = eng.raw_connection()
    cursor = raw.cursor()
    foreign_keys_enabled = None
    try:
      foreign_keys_enabled = int(
        cursor.execute("PRAGMA foreign_keys").fetchone()[0]
      )
      raw.commit()
      cursor.execute("PRAGMA foreign_keys=OFF")
      cursor.execute("BEGIN IMMEDIATE")
      for table in history_tables:
        if not cursor.execute(
          f'PRAGMA foreign_key_list("{table}")'
        ).fetchall():
          continue
        inert_table = f"{table}__inert"
        cursor.execute(f'DROP TABLE IF EXISTS "{inert_table}"')
        cursor.execute(
          f'CREATE TABLE "{inert_table}" AS SELECT * FROM "{table}"'
        )
        cursor.execute(f'DROP TABLE "{table}"')
        cursor.execute(f'ALTER TABLE "{inert_table}" RENAME TO "{table}"')
      raw.commit()
    except BaseException:
      raw.rollback()
      raise
    finally:
      try:
        if foreign_keys_enabled is not None:
          cursor.execute(f"PRAGMA foreign_keys={foreign_keys_enabled}")
      finally:
        cursor.close()
        raw.close()
    return

  if eng.dialect.name == "postgresql":
    inspector = sa_inspect(eng)
    quote = eng.dialect.identifier_preparer.quote
    with eng.begin() as conn:
      for table in history_tables:
        for foreign_key in inspector.get_foreign_keys(table):
          name = foreign_key.get("name")
          if not name:
            raise RuntimeError(
              f"cannot detach unnamed foreign key from {table}"
            )
          conn.execute(text(
            f"ALTER TABLE {quote(table)} DROP CONSTRAINT {quote(name)}"
          ))
    return

  raise RuntimeError(
    f"Gauntlet history detachment does not support {eng.dialect.name}"
  )


def _add_stable_app_package_identities(eng) -> None:
  """Separate package, source-trust, and service identities from app slugs."""
  from sqlalchemy import inspect as sa_inspect, text

  columns = {
    column["name"] for column in sa_inspect(eng).get_columns("apps")
  }
  additions = {
    "package_id": "VARCHAR(128) NULL",
    "source_identity": "VARCHAR(256) NULL",
    "service_id": "VARCHAR(128) NULL",
  }
  with eng.begin() as conn:
    for name, definition in additions.items():
      if name not in columns:
        conn.execute(text(f"ALTER TABLE apps ADD COLUMN {name} {definition}"))
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS ix_apps_package_id "
      "ON apps (package_id)"
    ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_apps_source_identity "
      "ON apps (source_identity)"
    ))
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS ix_apps_service_id "
      "ON apps (service_id)"
    ))

    # Existing accepted services remain reachable at exactly their current
    # route. Their next reviewed manifest may give the contract a permanent id
    # without leaving this legacy slug exposed as a second alias.
    if not {"id", "slug", "capability_contract"}.issubset(columns):
      return
    rows = conn.execute(text(
      "SELECT id, slug, capability_contract, service_id FROM apps"
    )).all()
    for app_id, slug, raw_contract, service_id in rows:
      if service_id is not None:
        continue
      try:
        contract = (
          json.loads(raw_contract)
          if isinstance(raw_contract, str)
          else raw_contract
        )
      except (TypeError, ValueError, json.JSONDecodeError):
        continue
      service = contract.get("service") if isinstance(contract, dict) else None
      if not isinstance(service, dict) or service.get("protocol") != "json-v1":
        continue
      conn.execute(text(
        "UPDATE apps SET service_id = :service_id WHERE id = :app_id"
      ), {"service_id": slug, "app_id": app_id})


def _add_app_service_aliases(eng) -> None:
  """Add explicit, removable routes for a bounded service rename window."""
  from sqlalchemy import text

  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS app_service_aliases ("
      "service_id VARCHAR(128) PRIMARY KEY, "
      "app_id INTEGER NOT NULL REFERENCES apps(id) ON DELETE CASCADE, "
      "created_at TIMESTAMP NOT NULL"
      ")"
    ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_app_service_aliases_app_id "
      "ON app_service_aliases (app_id)"
    ))


def _drop_platform_restart_executions(eng) -> None:
  """Drop the retired restart source-proof and execution-claim table."""
  from sqlalchemy import inspect as sa_inspect, text

  if "platform_restart_executions" not in sa_inspect(eng).get_table_names():
    return
  with eng.begin() as conn:
    conn.execute(text("DROP TABLE IF EXISTS platform_restart_executions"))


def _add_goal_plan_admission_revision(eng) -> None:
  """Checkpoint durable Goal progress at each provider admission."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chat_runs")}
  if "goal_plan_revision_at_admission" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE chat_runs ADD COLUMN "
      "goal_plan_revision_at_admission INTEGER NULL"
    ))


_GIT_APP_MIGRATION_IGNORE = """# Generated build output and vendored deps are not hand-written source.
dist/
.build/
node_modules/
__pycache__/
*.py[cod]
.pytest_cache/
.mypy_cache/
.ruff_cache/
.coverage
htmlcov/
*.log
.DS_Store
*.swp
*.swo
*~
.env
.env.local
.env.*.local
.build-*/
static/*
!static/store/
!static/store/**
.mobius-static-assets.json
*.bak
*.mobius-bak
*.mobius-drop-bak
init-cron.sh
init-cron.sh.tombstoned
.cron-pending.json
inputs/
runs/
settings.json
last-run.json
reflection-brief-template.html
fork-chat.sh
fork-session.sh
[0-9]*/
"""


def _git_app_migration_run(
  repo: Path, *args: str, check: bool = True,
) -> subprocess.CompletedProcess:
  """Run one migration-owned Git command without inheriting another repo."""
  env = dict(os.environ)
  for name in (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
    "GIT_OPTIONAL_LOCKS",
  ):
    env.pop(name, None)
  env.update({
    "GIT_CEILING_DIRECTORIES": str(repo.resolve().parent),
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "Never",
    "GIT_ASKPASS": "/bin/false",
    "SSH_ASKPASS": "/bin/false",
  })
  return subprocess.run(
    [
      "git", "-c", "user.name=Mobius", "-c",
      "user.email=mobius@localhost", "-C", str(repo), *args,
    ],
    capture_output=True, text=True, timeout=30, check=check, env=env,
  )


def _require_git_app_sources(eng) -> None:
  """Move every retained app onto the one supported local-Git source model.

  Existing files are authoritative. A missing entry is restored only from the
  durable App row, then one baseline commit becomes both local ``main`` and
  pristine ``upstream``. Catalog provenance is attached as ``origin`` without
  network I/O; its first accepted update replaces this finite migration bridge
  with the repository's real commit history.
  """
  from sqlalchemy import inspect, text
  from urllib.parse import unquote, urlparse

  inspector = inspect(eng)
  if "apps" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("apps")}
  required = {
    "id", "source_dir", "jsx_source", "manifest_url",
    "source_commit", "upstream_commit",
  }
  if not required.issubset(columns):
    return

  data_root = Path(os.environ.get("DATA_DIR", "/data")).resolve()
  apps_root = (data_root / "apps").resolve()
  apps_root.mkdir(parents=True, exist_ok=True)
  with eng.connect() as conn:
    rows = list(conn.execute(text(
      "SELECT id, source_dir, jsx_source, manifest_url, "
      "source_commit, upstream_commit FROM apps"
    )).mappings())

  def migrate_row(row) -> tuple[int, str, str] | None:
    raw_source_dir = row["source_dir"]
    if not isinstance(raw_source_dir, str) or not raw_source_dir.strip():
      return None
    source_dir = Path(raw_source_dir).resolve()
    if source_dir.parent != apps_root or source_dir.name.isdigit():
      # Other migrations own legacy path repair.  This migration only adopts
      # source directories already inside the managed app root; an unrelated
      # or synthetic row must not prevent the rest of the database starting.
      return None
    source_dir.mkdir(parents=True, exist_ok=True)
    entry = source_dir / "index.jsx"
    if not entry.exists():
      entry.write_text(str(row["jsx_source"] or ""), encoding="utf-8")

    if not (source_dir / ".git").is_dir():
      _git_app_migration_run(source_dir, "init", "-q", "-b", "main")
      (source_dir / ".gitignore").write_text(
        _GIT_APP_MIGRATION_IGNORE, encoding="utf-8",
      )
      _git_app_migration_run(source_dir, "add", "-A", ".")
      _git_app_migration_run(
        source_dir, "commit", "-q", "-m", "Capture existing app source",
        "--allow-empty",
      )
      _git_app_migration_run(source_dir, "branch", "upstream", "main")

    manifest_url = str(row["manifest_url"] or "").split("#", 1)[0]
    parsed = urlparse(manifest_url)
    parts = [unquote(part) for part in parsed.path.split("/") if part]
    has_origin = _git_app_migration_run(
      source_dir, "remote", "get-url", "origin", check=False,
    ).returncode == 0
    root_catalog_path = (
      len(parts) == 3
      or (len(parts) == 4 and parts[-1] == "mobius.json")
    )
    if (
      not has_origin
      and parsed.scheme == "https"
      and parsed.netloc == "raw.githubusercontent.com"
      and root_catalog_path
      and all(
        part not in {"", ".", ".."}
        and not part.startswith("-")
        and "\\" not in part
        for part in parts
      )
    ):
      owner, repository = parts[:2]
      _git_app_migration_run(
        source_dir, "remote", "add", "origin",
        f"https://github.com/{owner}/{repository}.git",
      )

    local_commit = _git_app_migration_run(
      source_dir, "rev-parse", "main",
    ).stdout.strip()
    upstream = _git_app_migration_run(
      source_dir, "rev-parse", "upstream", check=False,
    )
    if upstream.returncode != 0:
      _git_app_migration_run(source_dir, "branch", "upstream", local_commit)
      upstream_commit = local_commit
    else:
      upstream_commit = upstream.stdout.strip()
    return int(row["id"]), local_commit, upstream_commit

  updates: list[tuple[int, str, str]] = []
  for row in rows:
    try:
      update = migrate_row(row)
    except (OSError, subprocess.SubprocessError):
      # One damaged legacy app must not prevent the database or other apps
      # from upgrading. Its unchanged row remains eligible on the next boot.
      continue
    if update is not None:
      updates.append(update)

  with eng.begin() as conn:
    for app_id, local_commit, upstream_commit in updates:
      conn.execute(text(
        "UPDATE apps SET "
        "source_commit = COALESCE(source_commit, :source_commit), "
        "upstream_commit = COALESCE(upstream_commit, :upstream_commit) "
        "WHERE id = :app_id"
      ), {
        "app_id": app_id,
        "source_commit": local_commit,
        "upstream_commit": upstream_commit,
      })



def _add_chat_run_progress_lease(eng) -> None:
  """Add the progress-lease expiry column; legacy running rows stay NULL.

  NULL keeps pre-migration in-flight runs on the legacy dead-process recovery
  path until the next restart reconciles them; every new turn writes a real
  lease at start.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chat_runs")}
  if "progress_expires_at" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE chat_runs ADD COLUMN progress_expires_at TIMESTAMP NULL"
      ))


def _durable_goal_records(eng) -> None:
  """Copy historical intent once. Never infer failure from a failed attempt.

  Idempotent after a crash before the ledger commit. Old run snapshots remain
  history only; all new plan/outcome writes target chat_goals.
  """
  from sqlalchemy import JSON, bindparam, inspect, text

  if not {"chats", "chat_runs"}.issubset(inspect(eng).get_table_names()):
    return
  with eng.begin() as conn:
    conn.execute(text("""
      CREATE TABLE IF NOT EXISTS chat_goals (
        id VARCHAR(64) NOT NULL PRIMARY KEY,
        chat_id VARCHAR(36) NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
        objective TEXT NOT NULL,
        status VARCHAR(16) NOT NULL DEFAULT 'open',
        plan_json JSON,
        revision INTEGER NOT NULL DEFAULT 0,
        checkpoint TEXT,
        next_action TEXT,
        result TEXT,
        created_at TIMESTAMP NOT NULL,
        completed_at TIMESTAMP
      )
    """))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_goals_chat_id ON chat_goals (chat_id)"))
    existing = set(conn.execute(text("SELECT id FROM chat_goals")).scalars())
    dismissed = dict(conn.execute(text("SELECT id, dismissed_goal_id FROM chats")).all())
    grouped = {}
    for run in conn.execute(text("""
      SELECT id, chat_id, goal_id, goal_objective, status, started_at, ended_at,
             goal_plan_json, goal_plan_revision
      FROM chat_runs WHERE goal_id IS NOT NULL AND goal_objective IS NOT NULL
      ORDER BY started_at, id
    """)).mappings():
      run = dict(run)
      if isinstance(run["goal_plan_json"], str):
        run["goal_plan_json"] = json.loads(run["goal_plan_json"])
      grouped.setdefault(run["goal_id"], []).append(run)
    insert = text("""
      INSERT INTO chat_goals
        (id, chat_id, objective, status, plan_json, revision,
         created_at, completed_at, result)
      VALUES (:id, :chat_id, :objective, :status, :plan_json, :revision,
              :created_at, :completed_at, :result)
    """).bindparams(bindparam("plan_json", type_=JSON))
    for goal_id, runs in grouped.items():
      if goal_id in existing:
        continue
      first, latest = runs[0], runs[-1]
      owner = next((r for r in runs if r["goal_plan_json"] is not None), first)
      plan = owner["goal_plan_json"]
      if isinstance(plan, str):
        plan = json.loads(plan)
      tasks = plan.get("tasks") if isinstance(plan, dict) else None
      # Preserve old positive completion only when the saved plan proves all
      # obligations settled. Unplanned history stays conservatively open.
      complete = bool(tasks) and all(
        t.get("status") in {"completed", "cancelled"} for t in tasks
      ) and latest["status"] == "completed"
      status = "completed" if complete else "open"
      if dismissed.get(first["chat_id"]) == goal_id and not complete:
        status = "dismissed"
      elif latest["status"] == "stopped" and not complete:
        status = "stopped"
      conn.execute(insert, {
        "id": goal_id, "chat_id": first["chat_id"], "objective": first["goal_objective"],
        "status": status, "plan_json": plan, "revision": owner["goal_plan_revision"] or 0,
        "created_at": first["started_at"] or datetime(1970, 1, 1),
        "completed_at": latest["ended_at"] if complete else None,
        "result": "Migrated completed plan" if complete else None,
      })


def _add_chat_run_continuation_control(eng) -> None:
  """Persist recovery control on ChatRun instead of synthetic chat messages."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  columns = {
    column["name"] for column in inspector.get_columns("chat_runs")
  }
  if "continuation_json" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE chat_runs ADD COLUMN continuation_json JSON NULL"
    ))


def _add_chat_continuity_journal(eng) -> None:
  """Create the current-state row and immutable checkpoint journal."""
  from sqlalchemy import text

  with eng.begin() as conn:
    conn.execute(text("""
      CREATE TABLE IF NOT EXISTS chat_continuity (
        chat_id VARCHAR(64) NOT NULL PRIMARY KEY
          REFERENCES chats(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL DEFAULT 0,
        current_summary TEXT,
        covered_message_count INTEGER NOT NULL DEFAULT 0,
        covered_prefix_hash VARCHAR(64),
        updated_at TIMESTAMP NOT NULL
      )
    """))
    conn.execute(text("""
      CREATE TABLE IF NOT EXISTS chat_continuity_entries (
        chat_id VARCHAR(64) NOT NULL
          REFERENCES chats(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL,
        checkpoint_id VARCHAR(128) NOT NULL,
        run_id VARCHAR(64),
        digest TEXT NOT NULL,
        current_summary TEXT,
        requested_title VARCHAR(256),
        source_cursor_json JSON,
        covered_message_count INTEGER NOT NULL DEFAULT 0,
        covered_prefix_hash VARCHAR(64),
        legacy_markdown TEXT,
        created_at TIMESTAMP NOT NULL,
        PRIMARY KEY (chat_id, revision),
        CONSTRAINT uq_continuity_checkpoint UNIQUE (chat_id, checkpoint_id)
      )
    """))


def _add_run_delivered_input_boundary(eng) -> None:
  """Remember an SDK-accepted transcript prefix for each physical run."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chat_runs")}
  with eng.begin() as conn:
    if "delivered_message_count" not in columns:
      conn.execute(text(
        "ALTER TABLE chat_runs ADD COLUMN delivered_message_count INTEGER NULL"
      ))
    if "delivered_prefix_hash" not in columns:
      conn.execute(text(
        "ALTER TABLE chat_runs ADD COLUMN delivered_prefix_hash VARCHAR(64) NULL"
      ))



def _retire_chat_continuity_journal(eng) -> None:
  """Fold 0064's journal back into each chat's note.

  The journal briefly duplicated the note file with swapped section names.
  Each chat that saved into it gets its note rewritten in the ordinary format
  (Digest = current paragraph; Summary = earlier history plus every saved
  entry). Nothing maps the 0064 tables or 0065 run columns any more; they stay
  because a baked fallback platform may still map them.
  """
  import os
  import re
  from pathlib import Path

  from sqlalchemy import inspect as sa_inspect, text

  heading = re.compile(r"^## ", re.MULTILINE)

  def split_legacy(markdown: str) -> tuple[str, str]:
    """Return an old note's history and its trailing sections, losslessly."""
    body = markdown
    if body.startswith("---\n") and (end := body.find("\n---", 3)) != -1:
      body = body[end + 4:]
    summary = re.search(r"^## Summary[ \t]*$", body, re.MULTILINE)
    trailing = re.search(r"^## (?:Facts & intent|Related)[ \t]*$", body, re.MULTILINE)
    if summary is None:
      return heading.sub("### ", body.strip()), ""
    if trailing is None or trailing.start() < summary.end():
      return body[summary.end():].strip(), ""
    return body[summary.end():trailing.start()].strip(), body[trailing.start():].strip()

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if {"chats", "chat_continuity", "chat_continuity_entries"} <= tables:
    chats_dir = Path(os.environ.get("DATA_DIR", "/data")) / "shared" / "memory" / "chats"
    with eng.connect() as conn:
      states = conn.execute(text(
        "SELECT s.chat_id, s.current_summary, c.title FROM chat_continuity s "
        "JOIN chats c ON c.id = s.chat_id"
      )).all()
      for chat_id, current, title in states:
        history, trailing = [], ""
        for digest, legacy, created_at in conn.execute(text(
          "SELECT digest, legacy_markdown, created_at FROM chat_continuity_entries "
          "WHERE chat_id = :chat_id ORDER BY revision"
        ), {"chat_id": chat_id}):
          if legacy is not None:
            earlier, trailing = split_legacy(legacy)
            history.append(earlier)
          elif digest:
            stamp = str(created_at)[:16].replace("T", " ")
            history.append(f"### {stamp} UTC\n\n{heading.sub('### ', digest.strip())}")
        name = " ".join((title or "").split())
        note = (
          f"---\ntype: chat\ndescription: {name}\n---\n\n"
          f"## Digest\n\n{heading.sub('### ', (current or '').strip())}\n\n"
          "## Summary\n\n" + "\n\n".join(part for part in history if part)
          + (f"\n\n{trailing}" if trailing else "") + "\n"
        )
        path = chats_dir / chat_id / "index.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(".index.migrating")
        temporary.write_text(note, encoding="utf-8")
        os.replace(temporary, path)


def _rename_inkling_to_evolve(eng) -> None:
  """Follow the model service's rename of Möbius's Evolve model.

  The service now serves Evolve (Qwen3.8 Max) as ``evolve`` and rejects the
  old ``inkling`` id, so a saved choice still naming it could not run. Only a
  ``model`` field exactly equal to ``inkling`` changes, in chat settings, the
  shared agent settings (including background-agent providers), and a
  helper's stored model.
  """
  import json as _json
  import os as _os
  from pathlib import Path as _Path
  from sqlalchemy import inspect as sa_inspect, text

  def renamed(value):
    changed = False
    if isinstance(value, dict):
      for key, item in value.items():
        if key == "model" and item == "inkling":
          value[key] = "evolve"
          changed = True
        elif isinstance(item, (dict, list)):
          changed = renamed(item) or changed
    elif isinstance(value, list):
      for item in value:
        changed = renamed(item) or changed
    return changed

  inspector = sa_inspect(eng)
  if "chats" in inspector.get_table_names() and "agent_settings_json" in {
    c["name"] for c in inspector.get_columns("chats")
  }:
    with eng.begin() as conn:
      rows = conn.execute(text(
        "SELECT id, agent_settings_json FROM chats "
        "WHERE agent_settings_json LIKE '%inkling%'"
      )).fetchall()
      for chat_id, raw in rows:
        try:
          settings = _json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
          continue
        if renamed(settings):
          conn.execute(
            text("UPDATE chats SET agent_settings_json = :value WHERE id = :id"),
            {"value": _json.dumps(settings), "id": chat_id},
          )
  # A helper's stored model overrides its chat's settings on every later run.
  if "delegations" in inspector.get_table_names() and "model" in {
    c["name"] for c in inspector.get_columns("delegations")
  }:
    with eng.begin() as conn:
      conn.execute(text(
        "UPDATE delegations SET model = 'evolve' WHERE model = 'inkling'"
      ))
  shared = _Path(_os.environ.get("DATA_DIR", "/data")) / "shared" / "agent-settings.json"
  try:
    settings = _json.loads(shared.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return
  if renamed(settings):
    tmp = shared.with_suffix(".json.tmp")
    tmp.write_text(_json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    _os.replace(tmp, shared)


def _add_chat_drawer_covering_index(eng) -> None:
  """Serve the drawer's chat list from an index instead of chat rows.

  SQLite stores each row's transcript JSON inline, before the drawer columns,
  so reading any later column walks that row's whole overflow chain. Covering
  every column the list reads keeps it off the transcript pages entirely.
  Other databases store large values out of line and need no such index; the
  index is only an optimization, so a schema lacking a column skips it.
  """
  from sqlalchemy import inspect as sa_inspect, text

  covered = (
    "deleted_at", "id", "title", "updated_at", "activity_at", "pinned_at",
    "created_by_app_id", "has_messages", "pending_question_id", "project_id",
    "agent_settings_json",
  )
  if eng.dialect.name != "sqlite":
    return
  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  if not set(covered) <= {c["name"] for c in inspector.get_columns("chats")}:
    return
  with eng.begin() as conn:
    conn.execute(text(
      f"CREATE INDEX IF NOT EXISTS ix_chats_drawer ON chats ({', '.join(covered)})"
    ))


def _add_chat_pending_queue_index(eng) -> None:
  """Let the idle-queue watchdog find queued input without reading transcripts.

  SQLite stores each row's transcript JSON inline, before ``pending_messages``,
  so reading that column for every chat walks every transcript's overflow
  chain. This partial index holds only live chats whose queue is non-empty,
  normally a handful. The sweep's filter repeats this predicate term for term
  so SQLite can use it. Other databases store large values out of line; the
  index is only an optimization, so a schema lacking a column skips it.
  """
  from sqlalchemy import inspect as sa_inspect, text

  if eng.dialect.name != "sqlite":
    return
  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  columns = {c["name"] for c in inspector.get_columns("chats")}
  if not {"id", "deleted_at", "pending_messages"} <= columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_chats_pending_queue ON chats (id) "
      "WHERE deleted_at IS NULL AND CAST(pending_messages AS TEXT) != '[]'"
    ))
def _add_delegation_goal_task(eng) -> None:
  """Record which Goal plan task each helper works on.

  Helpers used to be matched to plan tasks only when their name equalled a
  task id. Existing rows keep exactly that link; new helpers record it at spawn.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "delegations" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("delegations")}
  if "goal_task_id" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE delegations ADD COLUMN goal_task_id VARCHAR(128) NULL"
    ))
    conn.execute(text("UPDATE delegations SET goal_task_id = task_key"))


def _add_delegation_result_identity(eng) -> None:
  """Record helper-result delivery per result instead of per helper.

  A follow-up starts a new child run and owes a new result, so delivery is now
  the child run id whose result reached the parent. An existing delivery
  timestamp covered the helper's latest run at the time: message_agent cleared
  it on every follow-up, so a set timestamp always refers to that run. The
  timestamp columns stay unmapped for a baked fallback platform, which reads
  only them: during such a fallback, results delivered since this migration
  may be delivered once more (a repeat, never a loss).
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "delegations" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("delegations")}
  # A result settled before any child run existed (source work that failed
  # or finished before starting) is recorded as delegations.SETTLED_BEFORE_START.
  latest_child_run = (
    "COALESCE((SELECT r.id FROM chat_runs r "
    "WHERE r.chat_id = delegations.child_chat_id "
    "ORDER BY r.started_at DESC, r.id DESC LIMIT 1), 'settled-before-start')"
  )
  with eng.begin() as conn:
    for column, legacy in (
      ("delivered_run_id", "parent_woken_at"),
      ("incorporated_run_id", "result_incorporated_at"),
    ):
      if column not in columns:
        conn.execute(text(
          f"ALTER TABLE delegations ADD COLUMN {column} VARCHAR(64) NULL"
        ))
      if legacy in columns:
        conn.execute(text(
          f"UPDATE delegations SET {column} = {latest_child_run} "
          f"WHERE {column} IS NULL AND {legacy} IS NOT NULL"
        ))


def _add_owner_timezone(eng) -> None:
  """Add the owner's durable IANA timezone (models.Owner.timezone).

  Nullable with no backfill: schedules keep server time until a shell
  reports the owner's zone.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "owner" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("owner")}
  if "timezone" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE owner ADD COLUMN timezone VARCHAR(64) NULL"))


def _record_schedule_provenance(eng) -> None:
  """Record who chose each app schedule declared before provenance existed.

  Until then every accepted update re-registered the manifest default in
  server time. A surviving zone-owned declaration, or a server-time one that
  differs from the accepted manifest default, was therefore set through the
  schedule route: the owner's choice. A server-time declaration equal to the
  default is the manifest's. Declarations that already have provenance stay.
  """
  import shlex
  from sqlalchemy import inspect as sa_inspect, text

  if "apps" not in sa_inspect(eng).get_table_names():
    return
  data_dir = Path(os.environ.get("DATA_DIR", "/data"))
  with eng.connect() as conn:
    apps = conn.execute(text("SELECT id, runtime_revision FROM apps")).all()
  for app_id, revision in apps:
    state = data_dir / "apps" / str(int(app_id)) / "schedule"
    target = state / "choice.json"
    try:
      declared = (state / "init-cron.sh").read_text(encoding="utf-8")
    except OSError:
      continue
    entry = re.search(
      r"""^\s*ENTRY=(?:"([^"]+)"|'([^']+)')\s*$""", declared, re.M,
    )
    if target.exists() or entry is None:
      continue
    try:
      tokens = shlex.split(entry.group(1) or entry.group(2))
    except ValueError:
      continue
    fields = 1 if tokens and tokens[0].startswith("@") else 5
    cron = " ".join(tokens[:fields])
    paths = [token for token in tokens[fields:] if not token.isdigit()]
    if not paths:
      continue
    default = None
    if revision:
      try:
        manifest = json.loads((
          data_dir / "app-runtime" / str(int(app_id)) / revision
          / "mobius.json"
        ).read_text(encoding="utf-8"))
        default = (manifest.get("schedule") or {}).get("default")
      except (OSError, ValueError, AttributeError):
        default = None
    zone = re.search(r'^SCHEDULE_TZ="([^"\n]+)"\s*$', declared, re.M)
    source = re.search(r'^SCHEDULE_SOURCE="([^"\n]+)"\s*$', declared, re.M)
    if zone and source:
      choice = {"source": "owner", "cron": source.group(1).strip(),
                "timezone": zone.group(1)}
    else:
      choice = {"source": "manifest" if cron == default else "owner",
                "cron": cron, "timezone": None}
    choice.update(job=Path(paths[-1]).name, manifest_default=default)
    tmp = target.with_name(f".{target.name}.migration.tmp")
    tmp.write_text(json.dumps(choice, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)


def _move_schedule_state_out_of_app_data(eng) -> None:
  """Move each app's schedule declaration out of the app's own data tree.

  ``choice.json`` and ``init-cron.sh`` lived in ``apps/<id>/schedule/``, which
  the app's storage token, its Edit-role agents and Clear data all reach.
  Reconciliation trusts them, so they now live in the platform-owned
  ``app-schedules/<id>/`` (``app_cron.schedule_state_dir``). This runs once
  from the ledger, never at every boot: afterwards the old folder is ordinary
  app data, and adopting what an app wrote there would undo the move.

  Each file is copied before the old one is removed, so an interrupted run
  repeats safely. The data-folder copy replaces one already in
  ``app-schedules/``: both exist only when an older backup was restored over
  this layout, and the backup is the schedule being restored. Symlinks are
  never followed, and anything else in the old folder stays as app data.
  """
  import shutil

  from sqlalchemy import inspect as sa_inspect, text

  if "apps" not in sa_inspect(eng).get_table_names():
    return
  data_dir = Path(os.environ.get("DATA_DIR", "/data"))
  with eng.connect() as conn:
    app_ids = conn.execute(text("SELECT id FROM apps")).scalars().all()
  for app_id in app_ids:
    old_dir = data_dir / "apps" / str(int(app_id)) / "schedule"
    new_dir = data_dir / "app-schedules" / str(int(app_id))
    if old_dir.is_symlink() or not old_dir.is_dir():
      continue
    for name in ("choice.json", "init-cron.sh"):
      old = old_dir / name
      if old.is_symlink() or not old.is_file():
        continue
      new_dir.mkdir(parents=True, exist_ok=True)
      tmp = new_dir / f".{name}.migration.tmp"
      shutil.copy2(old, tmp)
      os.replace(tmp, new_dir / name)
      old.unlink()
    try:
      old_dir.rmdir()
    except OSError:
      pass


def _add_notification_seen_at(eng) -> None:
  """Keep old history, but do not count pre-upgrade rows as new arrivals."""
  from sqlalchemy import inspect as sa_inspect, text

  if "notifications" not in sa_inspect(eng).get_table_names():
    return
  if "seen_at" in {c["name"] for c in sa_inspect(eng).get_columns("notifications")}:
    return
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE notifications ADD COLUMN seen_at DATETIME NULL"))
    conn.execute(text("UPDATE notifications SET seen_at = sent_at WHERE seen_at IS NULL"))


def _add_chat_archive(eng) -> None:
  """Add owner chat archiving (models.Chat.archived_at) to the drawer index.

  Nullable with no backfill: every existing chat stays in Recents. The drawer
  list projects the new column, so SQLite's covering index is replaced under a
  new name (``CREATE INDEX IF NOT EXISTS`` matches names only, so reusing
  ``ix_chats_drawer`` would silently keep the old column set).
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chats")}
  with eng.begin() as conn:
    if "archived_at" not in columns:
      conn.execute(text("ALTER TABLE chats ADD COLUMN archived_at DATETIME NULL"))
      columns.add("archived_at")
    if eng.dialect.name != "sqlite":
      return
    covered = (
      "deleted_at", "id", "title", "updated_at", "activity_at", "pinned_at",
      "archived_at", "created_by_app_id", "has_messages", "pending_question_id",
      "project_id", "agent_settings_json",
    )
    if not set(covered) <= columns:
      return
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_chats_drawer_v2 "
      f"ON chats ({', '.join(covered)})"
    ))
    conn.execute(text("DROP INDEX IF EXISTS ix_chats_drawer"))


def _allow_chat_owned_delegations(eng) -> None:
  """Allow core helpers without inventing an installed app.

  Preserve every legacy column/row/index/trigger. SQLite cannot drop NOT NULL
  in place; creating the replacement before dropping the original avoids
  retargeting incoming foreign keys to a temporary table name.
  """
  import re
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "delegations" not in inspector.get_table_names():
    return
  column = next(c for c in inspector.get_columns("delegations") if c["name"] == "app_id")
  if column["nullable"]:
    return
  if eng.dialect.name != "sqlite":
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE delegations ALTER COLUMN app_id DROP NOT NULL"))
    return
  raw = eng.raw_connection()
  cursor = raw.cursor()
  foreign_keys = cursor.execute("PRAGMA foreign_keys").fetchone()[0]
  try:
    cursor.execute("PRAGMA foreign_keys=OFF")
    cursor.execute("BEGIN IMMEDIATE")
    original = cursor.execute(
      "SELECT sql FROM sqlite_master WHERE type='table' AND name='delegations'"
    ).fetchone()[0]
    changed, count = re.subn(
      r'("app_id"|\bapp_id\b)(\s+INTEGER)\s+NOT\s+NULL',
      r'\1\2', original, flags=re.IGNORECASE,
    )
    if count != 1:
      raise RuntimeError("Cannot identify delegation app ownership column")
    objects = cursor.execute(
      "SELECT sql FROM sqlite_master WHERE tbl_name='delegations' "
      "AND type IN ('index','trigger') AND sql IS NOT NULL"
    ).fetchall()
    columns = [r[1] for r in cursor.execute("PRAGMA table_info(delegations)")]
    names = ", ".join('"' + name.replace('"', '""') + '"' for name in columns)
    cursor.execute(
      "CREATE TABLE delegations__core_0074 (" + changed.partition("(")[2]
    )
    cursor.execute(
      f"INSERT INTO delegations__core_0074 ({names}) SELECT {names} FROM delegations"
    )
    cursor.execute("DROP TABLE delegations")
    cursor.execute("ALTER TABLE delegations__core_0074 RENAME TO delegations")
    for (sql,) in objects:
      cursor.execute(sql)
    raw.commit()
  except BaseException:
    raw.rollback()
    raise
  finally:
    cursor.execute(f"PRAGMA foreign_keys={int(foreign_keys)}")
    cursor.close()
    raw.close()


def _add_legacy_helper_interruption(eng) -> None:
  """Store the one-time cutover verdict without changing historical scope."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "delegations" not in inspector.get_table_names():
    return
  if "interrupted_at" in {
    column["name"] for column in inspector.get_columns("delegations")
  }:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE delegations ADD COLUMN interrupted_at DATETIME NULL"
    ))


def _add_note_recovery_attempted(eng) -> None:
  """Retain the one-shot size-recovery budget across physical restarts."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  if "note_recovery_attempted" in {c["name"] for c in inspector.get_columns("chat_runs")}:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE chat_runs ADD COLUMN note_recovery_attempted BOOLEAN NOT NULL DEFAULT 0"
    ))
def _add_agent_write_journal(eng) -> None:
  """Add empty shared write-delivery records without changing chat history."""
  from sqlalchemy import text
  with eng.begin() as conn:
    conn.execute(text("""
      CREATE TABLE IF NOT EXISTS agent_write_streams (
        run_id VARCHAR(64) NOT NULL PRIMARY KEY REFERENCES chat_runs(id) ON DELETE CASCADE,
        chat_id VARCHAR(64) NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
        sealed BOOLEAN NOT NULL, accepted_count INTEGER NOT NULL,
        accepted_bytes INTEGER NOT NULL, diagnostics JSON NOT NULL,
        item_receipts JSON NOT NULL, failure_delivered_by VARCHAR(64)
      )
    """))
    conn.execute(text("""
      CREATE TABLE IF NOT EXISTS agent_write_intents (
        root_run_id VARCHAR(64) NOT NULL, operation_id VARCHAR(100) NOT NULL,
        chat_id VARCHAR(64) NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
        source_run_id VARCHAR(64) NOT NULL REFERENCES chat_runs(id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL, item_id VARCHAR(256) NOT NULL,
        item_fingerprint VARCHAR(64) NOT NULL, tool VARCHAR(100) NOT NULL,
        arguments_json TEXT NOT NULL, status VARCHAR(16) NOT NULL,
        stage VARCHAR(32) NOT NULL, reason VARCHAR(500),
        created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL,
        PRIMARY KEY (root_run_id, operation_id)
      )
    """))
    for statement in (
      "CREATE INDEX IF NOT EXISTS ix_agent_write_streams_chat_id ON agent_write_streams(chat_id)",
      "CREATE INDEX IF NOT EXISTS ix_agent_write_intents_chat_id ON agent_write_intents(chat_id)",
      "CREATE INDEX IF NOT EXISTS ix_agent_write_run_order ON agent_write_intents(source_run_id,status,ordinal)",
      "CREATE INDEX IF NOT EXISTS ix_agent_write_item ON agent_write_intents(source_run_id,item_id)",
    ):
      conn.execute(text(statement))


def _add_chat_run_browser_lineage(eng) -> None:
  """Retain the browser initiator on physical runs across restarts."""
  from sqlalchemy import inspect as sa_inspect, text

  for table in ("chat_runs", "delegations"):
    inspector = sa_inspect(eng)
    if not inspector.has_table(table):
      continue
    columns = {c["name"] for c in inspector.get_columns(table)}
    with eng.begin() as conn:
      if "browser_grant_id" not in columns:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN browser_grant_id VARCHAR(64)"))
      if "browser_grant_epoch" not in columns:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN browser_grant_epoch INTEGER"))
      conn.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_{table}_browser_grant_id "
        f"ON {table} (browser_grant_id)"
      ))


def _add_browser_access_tables(eng) -> None:
  """Create empty sharing tables; frozen DDL never grants access."""
  from sqlalchemy import inspect as sa_inspect, text
  if not sa_inspect(eng).has_table("owner"):
    return
  statements = (
    "CREATE TABLE IF NOT EXISTS browser_access_grants (id VARCHAR(64) NOT NULL PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES owner(id), label VARCHAR(128) NOT NULL, epoch INTEGER NOT NULL, created_at TIMESTAMP NOT NULL, revoked_at TIMESTAMP)",
    "CREATE INDEX IF NOT EXISTS ix_browser_access_grants_owner_id ON browser_access_grants(owner_id)",
    "CREATE TABLE IF NOT EXISTS browser_access_invites (id VARCHAR(64) NOT NULL PRIMARY KEY, grant_id VARCHAR(64) NOT NULL REFERENCES browser_access_grants(id), secret_hash VARCHAR(64) NOT NULL, owner_token_epoch INTEGER NOT NULL, created_at TIMESTAMP NOT NULL, expires_at TIMESTAMP NOT NULL, consumed_at TIMESTAMP)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_browser_access_invites_secret_hash ON browser_access_invites(secret_hash)",
    "CREATE INDEX IF NOT EXISTS ix_browser_access_invites_grant_id ON browser_access_invites(grant_id)",
    "CREATE TABLE IF NOT EXISTS browser_access_sessions (id VARCHAR(64) NOT NULL PRIMARY KEY, grant_id VARCHAR(64) NOT NULL REFERENCES browser_access_grants(id), secret_hash VARCHAR(64) NOT NULL, owner_token_epoch INTEGER NOT NULL, created_at TIMESTAMP NOT NULL, idle_expires_at TIMESTAMP NOT NULL, revoked_at TIMESTAMP)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_browser_access_sessions_secret_hash ON browser_access_sessions(secret_hash)",
    "CREATE INDEX IF NOT EXISTS ix_browser_access_sessions_grant_id ON browser_access_sessions(grant_id)",
  )
  with eng.begin() as conn:
    for statement in statements:
      conn.execute(text(statement))


def _add_embed_browser_lineage(eng) -> None:
  """Embedded app chats retain the browser authority that opened them."""
  from sqlalchemy import inspect as sa_inspect, text
  if not sa_inspect(eng).has_table("chat_embed_grants"):
    return
  columns = {c["name"] for c in sa_inspect(eng).get_columns("chat_embed_grants")}
  with eng.begin() as conn:
    for name, sqltype in (("browser_grant_id", "VARCHAR(64)"), ("browser_grant_epoch", "INTEGER"), ("browser_session_id", "VARCHAR(64)")):
      if name not in columns:
        conn.execute(text(f"ALTER TABLE chat_embed_grants ADD COLUMN {name} {sqltype}"))


def _add_embed_delegation_lineage(eng) -> None:
  """Embedded app chats retain the agent lineage and app acceptance of the
  token that opened them. Existing grants keep no acceptance, so a live
  session of an app with a recorded acceptance ends and is opened again."""
  from sqlalchemy import inspect as sa_inspect, text
  if not sa_inspect(eng).has_table("chat_embed_grants"):
    return
  columns = {c["name"] for c in sa_inspect(eng).get_columns("chat_embed_grants")}
  with eng.begin() as conn:
    for name, sqltype in (
      ("delegation_id", "VARCHAR(64)"), ("delegation_chat", "VARCHAR(64)"),
      ("via_agent_chat", "VARCHAR(64)"), ("consent_id", "VARCHAR(64)"),
    ):
      if name not in columns:
        conn.execute(text(f"ALTER TABLE chat_embed_grants ADD COLUMN {name} {sqltype}"))


def _add_browser_account_grants(eng) -> None:
  from sqlalchemy import inspect as sa_inspect, text
  if not sa_inspect(eng).has_table("browser_access_grants"):
    return
  columns = {c["name"] for c in sa_inspect(eng).get_columns("browser_access_grants")}
  with eng.begin() as conn:
    for name, sqltype in (
      ("kind", "VARCHAR(16) NOT NULL DEFAULT 'invitation'"),
      ("issuer", "VARCHAR(255)"), ("subject", "VARCHAR(128)"),
      ("recipient_handle", "VARCHAR(128)"), ("origin", "VARCHAR(255)"),
      ("remote_status", "VARCHAR(24)"),
      ("grantor_binding", "VARCHAR(128)"),
    ):
      if name not in columns:
        conn.execute(text(f"ALTER TABLE browser_access_grants ADD COLUMN {name} {sqltype}"))
    conn.execute(text("CREATE TABLE IF NOT EXISTS browser_account_pending (id VARCHAR(64) NOT NULL PRIMARY KEY, grant_id VARCHAR(64) NOT NULL REFERENCES browser_access_grants(id), state_hash VARCHAR(64) NOT NULL UNIQUE, cookie_hash VARCHAR(64) NOT NULL, verifier VARCHAR(128) NOT NULL, nonce VARCHAR(64) NOT NULL, grant_epoch INTEGER NOT NULL, owner_token_epoch INTEGER NOT NULL, issuer VARCHAR(255) NOT NULL, subject VARCHAR(128) NOT NULL, expires_at TIMESTAMP NOT NULL, consumed_at TIMESTAMP, verified_at TIMESTAMP, verified_expires_at TIMESTAMP)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_browser_account_pending_grant_id ON browser_account_pending(grant_id)"))
    conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_browser_account_pending_cookie_hash ON browser_account_pending(cookie_hash)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_browser_account_pending_expires_at ON browser_account_pending(expires_at)"))


def _add_goal_hold(eng) -> None:
  """Add explicit pause attribution without inventing intent for old stops."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_goals" not in inspector.get_table_names():
    return
  if "hold_json" not in {c["name"] for c in inspector.get_columns("chat_goals")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE chat_goals ADD COLUMN hold_json JSON"))


def _add_run_owner_input_at(eng) -> None:
  """Remember new owner admissions; never infer authority for historical runs."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  if "owner_input_at" not in {c["name"] for c in inspector.get_columns("chat_runs")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE chat_runs ADD COLUMN owner_input_at DATETIME"))


def _retire_quiet_write_sessions(eng) -> None:
  """Never resume a provider session that may hold the quiet-write instruction.

  The instruction rode on every turn from the moment the write journal was
  added (0078) until this release, and a resumed session keeps its own
  history, so the model keeps emitting frames nothing reads any more: raw text
  in the reply and a lost save. Every session a run used in that window is
  retired, and so is each chat's current session if the chat ran in it, which
  also covers runs that died before recording their session (a missing link is
  added already retired). A helper's
  session pointer is cleared instead (shared-host helpers resume through it
  rather than a session link), so its next follow-up gets the ordinary
  no-replay refusal. Idempotent; chat history is untouched.
  """
  from sqlalchemy import inspect as sa_inspect, text
  tables = set(sa_inspect(eng).get_table_names())
  if "chat_session_links" not in tables:
    return
  columns = {c["name"] for c in sa_inspect(eng).get_columns("chat_session_links")}
  with eng.begin() as conn:
    if "resume_retired_at" not in columns:
      conn.execute(text("ALTER TABLE chat_session_links ADD COLUMN resume_retired_at DATETIME"))
    if not {"schema_migrations", "chat_runs", "chats"} <= tables:
      return
    since = conn.execute(text(
      "SELECT applied_at FROM schema_migrations WHERE version = '0078_agent_write_journal'"
    )).scalar()
    if since is None:
      return  # This database never ran with the instruction.
    window = "SELECT chat_id FROM chat_runs WHERE started_at >= :since"
    conn.execute(text(f"""
      UPDATE chat_session_links SET resume_retired_at = :now
      WHERE resume_retired_at IS NULL AND (
        session_id IN (
          SELECT provider_session_id FROM chat_runs
          WHERE started_at >= :since AND provider_session_id IS NOT NULL
        )
        OR session_id IN (
          SELECT session_id FROM chats
          WHERE session_id IS NOT NULL AND id IN ({window})
        )
      )
    """), {"since": since, "now": datetime.now(UTC).replace(tzinfo=None)})
    conn.execute(text(f"""
      INSERT INTO chat_session_links
        (provider, session_id, chat_id, first_seen_at, last_seen_at, resume_retired_at)
      SELECT c.provider, c.session_id, MIN(c.id), :now, :now, :now FROM chats c
      WHERE c.session_id IS NOT NULL AND c.provider IS NOT NULL AND c.provider <> ''
        AND length(c.session_id) <= 128 AND c.id IN ({window})
        AND NOT EXISTS (
          SELECT 1 FROM chat_session_links l WHERE l.session_id = c.session_id
        )
      GROUP BY c.provider, c.session_id
    """), {"since": since, "now": datetime.now(UTC).replace(tzinfo=None)})
    if "delegations" in tables:
      conn.execute(text(f"""
        UPDATE chats SET session_id = NULL
        WHERE session_id IS NOT NULL
          AND id IN (SELECT child_chat_id FROM delegations)
          AND id IN ({window})
      """), {"since": since})


def _drop_agent_write_journal(eng) -> None:
  """Retire the text-frame write journal; saves are ordinary tool calls."""
  from sqlalchemy import inspect as sa_inspect, text
  tables = set(sa_inspect(eng).get_table_names())
  with eng.begin() as conn:
    for table in ("agent_write_intents", "agent_write_streams"):
      if table in tables:
        conn.execute(text(f"DROP TABLE {table}"))


def _add_app_shell_shortcuts(eng) -> None:
  """Per-app opt-out from shell shortcuts; see ``models.App.shell_shortcuts``.

  Existing apps default to true: shell shortcuts reach every app unless its
  manifest declares otherwise, which the next apply records.
  """
  from sqlalchemy import inspect as sa_inspect, text

  columns = {
    column["name"] for column in sa_inspect(eng).get_columns("apps")
  }
  if "shell_shortcuts" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE apps ADD COLUMN shell_shortcuts BOOLEAN "
      "NOT NULL DEFAULT TRUE"
    ))


def _move_chat_media_out_of_generated(eng) -> None:
  """Move old chat images from ``generated/`` to ``media/`` and relink them.

  Chat images once lived in ``chats/<id>/generated/`` and transcripts linked
  them as ``/api/chats/<id>/generated/<name>``. Current code writes and serves
  only ``media/``. Finding the old links needs a ``LIKE`` over every stored
  transcript, which no index can serve, so this runs once from the ledger
  instead of at every boot.

  Each step leaves a readable state if interrupted: copy into ``media/`` (the
  old copy stays), commit the link rewrite, then delete the old copy. Name
  collisions are checked before anything changes. A chat whose ``generated/``
  file would replace a different ``media/`` file is left exactly as it was
  and logged, so neither image is lost and boot is never blocked by it.
  """
  import filecmp
  import logging
  import shutil

  from sqlalchemy import bindparam, inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  columns = {column["name"] for column in inspector.get_columns("chats")}
  transcripts = [
    name for name in ("messages", "pending_messages") if name in columns
  ]
  if not transcripts:
    return
  chats_root = Path(os.environ.get("DATA_DIR", "/data")) / "chats"
  legacy_link = "'%/api/chats/' || id || '/generated/%'"
  with eng.connect() as conn:
    chat_ids = set(conn.execute(text(
      "SELECT id FROM chats WHERE " + " OR ".join(
        f"CAST({name} AS TEXT) LIKE {legacy_link}" for name in transcripts
      )
    )).scalars())
    # Orphaned directories without a chat row are left alone. ``os.path.isdir``
    # never raises, so a chat folder that can be listed but not entered is
    # skipped here and handled per chat below instead of stopping boot.
    on_disk = sorted(
      path.parent.name
      for path in chats_root.glob("*/generated")
      if os.path.isdir(path)
    ) if os.path.isdir(chats_root) else []
    for offset in range(0, len(on_disk), 500):
      chat_ids.update(conn.execute(
        text("SELECT id FROM chats WHERE id IN :ids").bindparams(
          bindparam("ids", expanding=True),
        ),
        {"ids": on_disk[offset:offset + 500]},
      ).scalars())

  def old_files(chat_id: str) -> list[Path]:
    old_dir = chats_root / chat_id / "generated"
    # Never follow a symlink: copying its target into media/ would serve a
    # file from outside the chat, which the media route otherwise refuses.
    if old_dir.is_symlink() or not old_dir.is_dir():
      return []
    return [
      source for source in old_dir.iterdir()
      if source.is_file() and not source.is_symlink()
    ]

  def first_collision(sources: list[Path], media_dir: Path) -> str | None:
    for source in sources:
      destination = media_dir / source.name
      if destination.exists() and (
        not destination.is_file()
        or not filecmp.cmp(source, destination, shallow=False)
      ):
        return source.name
    return None

  log = logging.getLogger(__name__)
  for chat_id in sorted(chat_ids):
    media_dir = chats_root / chat_id / "media"
    # Any file error leaves this chat exactly as it was, like a collision:
    # a one-time migration must never stop boot.
    try:
      sources = old_files(chat_id)
      collision = first_collision(sources, media_dir)
      if collision is not None:
        log.warning(
          "Left chat %s on legacy generated/ media: media/%s already exists "
          "with different bytes",
          chat_id, collision,
        )
        continue
      for source in sources:
        destination = media_dir / source.name
        if destination.exists():
          continue
        media_dir.mkdir(parents=True, exist_ok=True)
        # Copy under a temporary name so an interrupted copy never leaves a
        # truncated file that a retry would mistake for a collision.
        partial = media_dir / f".{source.name}.partial"
        shutil.copy2(source, partial)
        os.replace(partial, destination)
    except OSError as error:
      log.warning("Left chat %s on legacy generated/ media: %s", chat_id, error)
      continue
    # Bump updated_at only on chats whose links change: the browser reuses
    # its cached copy of a chat while updated_at matches.
    with eng.begin() as conn:
      conn.execute(text(
        "UPDATE chats SET " + ", ".join(
          f"{name} = REPLACE({name}, :old, :new)" for name in transcripts
        ) + ", updated_at = :now WHERE id = :chat_id AND (" + " OR ".join(
          f"CAST({name} AS TEXT) LIKE :pattern" for name in transcripts
        ) + ")"
      ), {
        "chat_id": chat_id,
        "old": f"/api/chats/{chat_id}/generated/",
        "new": f"/api/chats/{chat_id}/media/",
        "pattern": f"%/api/chats/{chat_id}/generated/%",
        "now": datetime.now(UTC).replace(tzinfo=None),
      })
    try:
      for source in sources:
        source.unlink()
      old_dir = chats_root / chat_id / "generated"
      if not old_dir.is_symlink() and old_dir.is_dir() and not any(old_dir.iterdir()):
        old_dir.rmdir()
    except OSError as error:
      log.warning(
        "Moved chat %s media but could not remove the old generated/ copy: %s",
        chat_id, error,
      )


def _swap_chat_note_sections(eng) -> None:
  """Name each chat note's sections for what they hold.

  ``## Digest`` used to hold the short, replaceable chat summary and
  ``## Summary`` the append-only full record. Each note keeps its content and
  order; the two platform headings the old readers recognised (the first line
  of each) trade names, and the recovery-coverage hash key follows the full
  record. Every note is first copied to ``backups/chat-notes-before-0083`` and
  each rewrite derives from that copy, so a crash part-way reruns to the same
  result; ``0086_drop_chat_note_backup`` deletes the copy once this is
  recorded. A note that is not valid UTF-8 is still renamed, byte for byte,
  rather than stopping boot.
  """
  import shutil

  del eng
  root = Path(os.environ.get("DATA_DIR", "/data"))
  chats_dir = root / "shared" / "memory" / "chats"
  backup = root / "backups" / "chat-notes-before-0083"
  complete = backup / ".complete"
  renamed = {"## digest": "## Summary", "## summary": "## Digest"}

  def swapped(note: str) -> str:
    lines = note.split("\n")
    body_start = 0
    if note.startswith("---\n"):
      end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
      if end is not None:
        body_start = end + 1
        for i in range(1, end):
          if lines[i].startswith("recovery_coverage:"):
            lines[i] = lines[i].replace('"summary_sha256"', '"digest_sha256"')
    seen: set[str] = set()
    for i in range(body_start, len(lines)):
      key = lines[i].strip().lower()
      if key in renamed and key not in seen:
        seen.add(key)
        lines[i] = renamed[key]
    return "\n".join(lines)

  if not complete.exists():
    shutil.rmtree(backup, ignore_errors=True)
    for note in chats_dir.glob("*/index.md"):
      target = backup / note.parent.name / "index.md"
      target.parent.mkdir(parents=True, exist_ok=True)
      shutil.copy2(note, target)
    backup.mkdir(parents=True, exist_ok=True)
    complete.touch()
  for saved in backup.glob("*/index.md"):
    live = chats_dir / saved.parent.name / "index.md"
    if not live.parent.is_dir():
      continue
    temporary = live.with_name(".index.migrating")
    note = saved.read_text(encoding="utf-8", errors="surrogateescape")
    temporary.write_text(swapped(note), encoding="utf-8", errors="surrogateescape")
    os.replace(temporary, live)


def _drop_chat_note_backup(eng) -> None:
  """Delete the note copy ``0083_swap_chat_note_sections`` made.

  The copy only made a crash during that migration safe to rerun. The ledger
  records it first, and keeping the copy would let a purged chat's note
  outlive the chat.
  """
  import shutil

  del eng
  root = Path(os.environ.get("DATA_DIR", "/data"))
  shutil.rmtree(root / "backups" / "chat-notes-before-0083", ignore_errors=True)


def _add_transcript_rows(eng, *, reconvert_all: bool = False) -> None:
  """Install the schema half of per-message transcript storage.

  This adds what the ORM does not own (creating the ORM-owned transcript
  tables too when run without ``create_all``), idempotently and in one
  transaction:

  * search entries (titles at seq -1, prose rows) with their FTS5 index;
  * triggers keeping those entries current for every writer, including the
    previous release, and removing every transcript-derived row with its
    chat (``chats_deleted``; the connection never enforces foreign keys);
  * while the previous release's ``chats.messages`` exists,
    ``chats_messages_written``, which clears a chat's conversion marker
    (``models.ChatTranscriptState``) whenever any writer updates that column.
    Existing chats start unconverted; transcript_rows converts them without
    blocking boot.

  ``reconvert_all`` (boot repair only, never the ledgered run) also clears
  every conversion marker in the same transaction; see
  ``ensure_transcript_triggers``.

  The previous release ignores all of this: it adds no column to ``chats``,
  and every trigger names only columns that release maps. SQLite only, the
  shipped persistence runtime.
  """
  prose_flag = 32  # transcript_rows.PROSE when this migration was written
  # Titles are stored stripped, as the previous search index stored them.
  whitespace = "char(32, 9, 10, 11, 12, 13)"

  if eng.dialect.name != "sqlite":
    raise RuntimeError(
      f"transcript rows require SQLite; unsupported database: {eng.dialect.name}"
    )
  prose_entry = (
    "INSERT INTO chat_search_entries (chat_id, seq, ts, role, text) "
    "SELECT NEW.chat_id, NEW.seq, "
    "CASE WHEN json_type(NEW.ts) = 'integer' THEN CAST(NEW.ts AS INTEGER) END, "
    f"NEW.role, json_extract(NEW.body, '$.content') WHERE NEW.flags & {prose_flag}; "
  )
  title_entry = (
    "DELETE FROM chat_search_entries WHERE chat_id = NEW.id AND seq = -1; "
    "INSERT INTO chat_search_entries (chat_id, seq, text) "
    f"SELECT NEW.id, -1, trim(NEW.title, {whitespace}) "
    f"WHERE coalesce(trim(NEW.title, {whitespace}), '') <> ''; "
  )
  with eng.begin() as conn:
    tables = {row[0] for row in conn.exec_driver_sql(
      "SELECT name FROM sqlite_master WHERE type = 'table'"
    )}
    if "chats" not in tables:
      return  # A partial schema without chats has no transcripts to own.
    # create_all normally made these first (models.ChatMessage,
    # ChatTranscriptState, ChatTranscriptDamage); the same DDL, frozen here,
    # lets the migration stand alone.
    for statement in (
      "CREATE TABLE IF NOT EXISTS chat_messages (chat_id VARCHAR(64) NOT NULL, "
      "seq INTEGER NOT NULL, message_key TEXT, message_id TEXT, client_id TEXT, "
      "role TEXT, ts TEXT, flags INTEGER NOT NULL, body TEXT NOT NULL, "
      "PRIMARY KEY (chat_id, seq), "
      "FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE)",
      "CREATE INDEX IF NOT EXISTS ix_chat_messages_message_key "
      "ON chat_messages (chat_id, message_key)",
      "CREATE INDEX IF NOT EXISTS ix_chat_messages_client_id "
      "ON chat_messages (chat_id, client_id)",
      "CREATE TABLE IF NOT EXISTS chat_transcript_state (chat_id VARCHAR(64) NOT NULL, "
      "PRIMARY KEY (chat_id), "
      "FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE)",
      "CREATE TABLE IF NOT EXISTS chat_transcript_damage (id INTEGER NOT NULL, "
      "chat_id VARCHAR(64) NOT NULL, raw BLOB NOT NULL, error TEXT NOT NULL, "
      "recorded_at DATETIME NOT NULL, PRIMARY KEY (id), "
      "FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE)",
      "CREATE INDEX IF NOT EXISTS ix_chat_transcript_damage_chat_id "
      "ON chat_transcript_damage (chat_id)",
    ):
      conn.exec_driver_sql(statement)
    columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(chats)")}
    legacy = "messages" in columns
    statements = [
      "CREATE TABLE IF NOT EXISTS chat_search_entries ("
      "id INTEGER PRIMARY KEY, chat_id VARCHAR(64) NOT NULL, seq INTEGER NOT NULL, "
      "ts BIGINT, role TEXT, text TEXT NOT NULL)",
      "CREATE UNIQUE INDEX IF NOT EXISTS ix_chat_search_entries_position "
      "ON chat_search_entries (chat_id, seq)",
      "CREATE VIRTUAL TABLE IF NOT EXISTS chat_search_entries_fts USING fts5("
      "text, content='chat_search_entries', content_rowid='id', "
      "tokenize='unicode61 remove_diacritics 2')",
      "CREATE TRIGGER IF NOT EXISTS chat_search_entries_ai AFTER INSERT ON chat_search_entries "
      "BEGIN INSERT INTO chat_search_entries_fts(rowid, text) VALUES (NEW.id, NEW.text); END",
      "CREATE TRIGGER IF NOT EXISTS chat_search_entries_ad AFTER DELETE ON chat_search_entries "
      "BEGIN INSERT INTO chat_search_entries_fts(chat_search_entries_fts, rowid, text) "
      "VALUES ('delete', OLD.id, OLD.text); END",
      "CREATE TRIGGER IF NOT EXISTS chat_messages_ai AFTER INSERT ON chat_messages "
      f"BEGIN {prose_entry}END",
      "CREATE TRIGGER IF NOT EXISTS chat_messages_ad AFTER DELETE ON chat_messages "
      "BEGIN DELETE FROM chat_search_entries WHERE chat_id = OLD.chat_id AND seq = OLD.seq; END",
      "CREATE TRIGGER IF NOT EXISTS chat_messages_au AFTER UPDATE ON chat_messages "
      "BEGIN DELETE FROM chat_search_entries WHERE chat_id = OLD.chat_id AND seq = OLD.seq; "
      f"{prose_entry}END",
      "CREATE TRIGGER IF NOT EXISTS chats_title_ai AFTER INSERT ON chats "
      f"BEGIN {title_entry}END",
      "CREATE TRIGGER IF NOT EXISTS chats_title_au AFTER UPDATE OF title ON chats "
      f"BEGIN {title_entry}END",
    ]
    if legacy:
      statements += [
        "CREATE TRIGGER IF NOT EXISTS chats_messages_written "
        "AFTER UPDATE OF messages ON chats "
        "BEGIN DELETE FROM chat_transcript_state WHERE chat_id = NEW.id; END",
      ]
    deleted = (
      "DELETE FROM chat_messages WHERE chat_id = OLD.id; "
      "DELETE FROM chat_search_entries WHERE chat_id = OLD.id; "
      "DELETE FROM chat_transcript_damage WHERE chat_id = OLD.id; "
      + "".join(
        # The previous release's own search index: hard-deleted prose must
        # not outlive its chat there either.
        f"DELETE FROM {table} WHERE chat_id = OLD.id; "
        for table in ("chat_search_docs", "chat_search_state") if table in tables
      )
      + "DELETE FROM chat_transcript_state WHERE chat_id = OLD.id; "
    )
    statements.append(
      f"CREATE TRIGGER IF NOT EXISTS chats_deleted AFTER DELETE ON chats BEGIN {deleted}END"
    )
    for statement in statements:
      conn.exec_driver_sql(statement)
    if reconvert_all and legacy:
      # Writes made while chats_messages_written was missing left their
      # markers behind; chats.messages is exact in every case (this
      # release's mirror or the previous release's newer write).
      conn.exec_driver_sql("DELETE FROM chat_transcript_state")
    # Titles are read from before the legacy column, so this never reads a
    # transcript; prose entries arrive as each chat converts.
    conn.exec_driver_sql(
      "INSERT OR IGNORE INTO chat_search_entries (chat_id, seq, text) "
      f"SELECT id, -1, trim(title, {whitespace}) FROM chats "
      f"WHERE coalesce(trim(title, {whitespace}), '') <> ''"
    )


# Triggers that keep transcript-derived data correct for every writer. Losing
# one (a later table rebuild drops a table's triggers) would silently leave
# search entries or a deleted chat's rows behind.
TRANSCRIPT_TRIGGERS = (
  "chats_deleted", "chats_title_ai", "chats_title_au",
  "chat_messages_ai", "chat_messages_ad", "chat_messages_au",
  "chat_search_entries_ai", "chat_search_entries_ad",
)


def ensure_transcript_triggers(eng) -> list[str]:
  """Reinstall missing transcript triggers; boot-time, after migrations.

  The ledger never reruns 0087 or 0123, so this one-``sqlite_master``-read
  check is what keeps the triggers present. 0087's frozen DDL reinstalls
  the search triggers; rerunning the idempotent 0123 then gives
  ``chats_deleted`` its current body and drops what 0087 recreates for the
  retired mirror. Returns the names it found missing (normally none).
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
    _add_transcript_rows(eng)
    _retire_transcript_mirror(eng)
    _repair_transcript_derived_rows(eng)
  return missing


def _repair_transcript_derived_rows(eng) -> None:
  """Bring derived rows back in line after triggers were missing.

  Chats hard-deleted while ``chats_deleted`` was missing left their rows,
  search entries and damage records behind, and titles changed while a
  title trigger was missing left stale entries. Both are derived data, so
  they are removed and the title entries rebuilt from ``chats``; prose
  entries follow their rows.
  """
  whitespace = "char(32, 9, 10, 11, 12, 13)"
  with eng.begin() as conn:
    for table in ("chat_messages", "chat_search_entries", "chat_transcript_damage"):
      conn.exec_driver_sql(
        f"DELETE FROM {table} WHERE chat_id NOT IN (SELECT id FROM chats)"
      )
    conn.exec_driver_sql("DELETE FROM chat_search_entries WHERE seq = -1")
    # 0087's own title rebuild, kept as a copy: the ledger hashes 0087's code
    # and everything it references, so the two cannot share one definition.
    # Rebuilding in this transaction keeps the DELETE and the INSERT atomic.
    conn.exec_driver_sql(
      "INSERT INTO chat_search_entries (chat_id, seq, text) "
      f"SELECT id, -1, trim(title, {whitespace}) FROM chats "
      f"WHERE coalesce(trim(title, {whitespace}), '') <> ''"
    )


def _goal_execution_identity(eng) -> None:
  """Atomically snapshot legacy schema and ownership under the writer lock."""
  from sqlalchemy import inspect as sa_inspect, text

  with eng.connect() as conn:
    sqlite = eng.dialect.name == "sqlite"
    foreign_keys = None
    try:
      if sqlite:
        # SQLite's deferred BEGIN does not protect SELECTs or schema DDL.
        # Disable FK enforcement before BEGIN for the lossless table rebuild;
        # every schema read, copy and ownership write then shares one lock.
        foreign_keys = conn.exec_driver_sql("PRAGMA foreign_keys").scalar()
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.commit()
        conn.exec_driver_sql("BEGIN IMMEDIATE")
      else:
        conn.begin()
      inspector = sa_inspect(conn)
      tables = set(inspector.get_table_names())
      if not {"chat_goals", "delegations"}.issubset(tables):
        conn.rollback()
        return
      for table, name in (("chat_goals", "completion_run_id"), ("delegations", "goal_id")):
        if name not in {column["name"] for column in inspector.get_columns(table)}:
          conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} VARCHAR(64) NULL"))

      if sqlite:
        # Preserve every historical column, row, explicit index and trigger.
        original = conn.exec_driver_sql(
          "SELECT sql FROM sqlite_master WHERE type='table' AND name='delegations'"
        ).scalar()
        changed, count = re.subn(
          r",?\s*CONSTRAINT\s+uq_delegations_parent_root_task\s+UNIQUE\s*"
          r"\(\s*parent_root_run_id\s*,\s*task_key\s*\)",
          "", original, count=1, flags=re.IGNORECASE,
        )
        if count:
          objects = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE tbl_name='delegations' "
            "AND type IN ('index','trigger') AND sql IS NOT NULL"
          ).scalars().all()
          columns = ", ".join(
            '"' + row[1].replace('"', '""') + '"'
            for row in conn.exec_driver_sql("PRAGMA table_info(delegations)")
          )
          changed, renamed = re.subn(
            r'^(CREATE\s+TABLE\s+)("?delegations"?)',
            r'\1delegations__0086', changed, count=1, flags=re.IGNORECASE,
          )
          if renamed != 1:
            raise RuntimeError("Cannot identify delegations table declaration")
          conn.exec_driver_sql(changed)
          conn.exec_driver_sql(
            f"INSERT INTO delegations__0086 ({columns}) SELECT {columns} FROM delegations"
          )
          conn.exec_driver_sql("DROP TABLE delegations")
          conn.exec_driver_sql("ALTER TABLE delegations__0086 RENAME TO delegations")
          for sql in objects:
            conn.exec_driver_sql(sql)
      else:
        conn.execute(text(
          "ALTER TABLE delegations DROP CONSTRAINT IF EXISTS uq_delegations_parent_root_task"
        ))

      conn.execute(text("CREATE TABLE IF NOT EXISTS goal_identity_0086_snapshot ("
                        "record_kind VARCHAR(16), delegation_id VARCHAR(64), "
                        "goal_id VARCHAR(64), PRIMARY KEY (record_kind, delegation_id))"))
      first_snapshot = conn.execute(text(
        "SELECT 1 FROM goal_identity_0086_snapshot "
        "WHERE record_kind='migration' AND delegation_id='0086'"
      )).first() is None
      if first_snapshot:
        goals = [dict(row) for row in conn.execute(text(
          "SELECT id, chat_id, status FROM chat_goals"
        )).mappings()]
        runs = [dict(row) for row in conn.execute(text(
          "SELECT id, root_run_id, chat_id, goal_id FROM chat_runs"
        )).mappings()]
        rows = [dict(row) for row in conn.execute(text(
          "SELECT id, parent_chat_id, parent_root_run_id, child_chat_id, "
          "app_id, source_work_id, goal_id FROM delegations"
        )).mappings()]
        goals_by_chat = {}
        for goal in goals:
          goals_by_chat.setdefault(goal["chat_id"], set()).add(goal["id"])
        runs_by_chat_root = {}
        for run in runs:
          chat, goal_id = run["chat_id"], run["goal_id"]
          if goal_id and goal_id in goals_by_chat.get(chat, ()):
            for root in {run["root_run_id"], run["id"]}:
              runs_by_chat_root.setdefault((chat, root), set()).add(goal_id)
        owned = {row["id"]: row["goal_id"] for row in rows if row["goal_id"]}
        # Exact same-chat historical root=Goal ID is authoritative. Otherwise a
        # root's runs must establish precisely one Goal in that parent chat.
        from collections import deque

        eligible = {row["id"]: row for row in rows
                    if not row["app_id"] and not row["source_work_id"]}
        by_child_chat = {}
        for row in eligible.values():
          by_child_chat.setdefault(row["child_chat_id"], []).append(row["id"])
        children = {id_: [] for id_ in eligible}
        remaining_parents = {}
        for id_, row in eligible.items():
          parents = by_child_chat.get(row["parent_chat_id"], ())
          remaining_parents[id_] = len(parents)
          for parent in parents:
            children[parent].append(id_)
        ready = deque(id_ for id_, count in remaining_parents.items() if count == 0)
        parent_goals = {id_: set() for id_ in eligible}
        inferred = []
        while ready:
          id_ = ready.popleft()
          row = eligible[id_]
          chat, root = row["parent_chat_id"], row["parent_root_run_id"]
          parents = parent_goals[id_]
          direct = {root} if root in goals_by_chat.get(chat, ()) else set()
          candidates = direct or runs_by_chat_root.get((chat, root), set()) or parents
          if not row["goal_id"] and len(candidates) == 1 and (
              not parents or candidates == parents):
            goal_id = next(iter(candidates))
            owned[id_] = goal_id
            inferred.append({"id": id_, "goal": goal_id})
          for child in children[id_]:
            if id_ in owned:
              parent_goals[child].add(owned[id_])
            remaining_parents[child] -= 1
            if remaining_parents[child] == 0:
              ready.append(child)
        # Unprocessed nodes are cycles or descend from cycles, so their
        # ancestry cannot establish ownership. Snapshot every row regardless.
        # Stage the inferred map in one statement, not one UPDATE per helper.
        # The staging primary key keeps each ownership lookup indexed.
        if inferred:
          conn.execute(text("CREATE TEMPORARY TABLE goal_identity_0086_inferred ("
                            "id VARCHAR(64) PRIMARY KEY, goal_id VARCHAR(64))"))
          projection = ("SELECT key, value FROM json_each(:ownership)" if sqlite else
                        "SELECT key, value FROM jsonb_each_text(CAST(:ownership AS jsonb))")
          conn.execute(text("INSERT INTO goal_identity_0086_inferred (id, goal_id) " + projection),
                       {"ownership": json.dumps({row["id"]: row["goal"] for row in inferred})})
          conn.execute(text(
            "UPDATE delegations SET goal_id=(SELECT i.goal_id "
            "FROM goal_identity_0086_inferred i WHERE i.id=delegations.id) "
            "WHERE goal_id IS NULL AND id IN (SELECT id FROM goal_identity_0086_inferred)"
          ))
          conn.execute(text("DROP TABLE goal_identity_0086_inferred"))
        # NULL records are completed examination, never future inference work.
        conn.execute(text(
          "INSERT INTO goal_identity_0086_snapshot (record_kind, delegation_id, goal_id) "
          "SELECT 'delegation', id, goal_id FROM delegations"
        ))
        if "chat_waits" in tables:
          conn.execute(text(
            "UPDATE chat_waits SET goal_id=COALESCE(goal_id, "
            "(SELECT r.goal_id FROM chat_runs r WHERE r.id=chat_waits.created_by_run_id "
            "AND r.chat_id=chat_waits.chat_id)), "
            "root_run_id=(SELECT COALESCE(r.root_run_id,r.id) FROM chat_runs r "
            "WHERE r.id=chat_waits.created_by_run_id AND r.chat_id=chat_waits.chat_id) "
            "WHERE root_run_id IS NULL AND created_by_run_id IS NOT NULL "
            "AND kind IN ('command','timer','github_checks')"
          ))
        conn.execute(text(
          # UPDATE FROM probes the Goal primary key once per grouped run;
          # a correlated CTE lookup can scan every completion for each Goal.
          "UPDATE chat_goals SET completion_run_id=c.run FROM "
          "(SELECT goal_id, chat_id, MIN(id) AS run FROM chat_runs "
          "WHERE goal_id IS NOT NULL GROUP BY goal_id, chat_id HAVING COUNT(*)=1) c "
          "WHERE chat_goals.id=c.goal_id AND chat_goals.chat_id=c.chat_id "
          "AND chat_goals.completion_run_id IS NULL "
          "AND chat_goals.status IN ('completed','cannot_complete','cancelled')"
        ))
        # The marker and every schema/backfill write commit together.
        conn.execute(text(
          "INSERT INTO goal_identity_0086_snapshot (record_kind, delegation_id, goal_id) "
          "VALUES ('migration', '0086', NULL)"
        ))
      else:
        # Retry does no Python full-data reads/indexing under the writer lock.
        # New runtime rows retain their saved ownership, including NULL.
        conn.execute(text(
          "INSERT INTO goal_identity_0086_snapshot (record_kind, delegation_id, goal_id) "
          "SELECT 'delegation', d.id, d.goal_id FROM delegations d WHERE NOT EXISTS "
          "(SELECT 1 FROM goal_identity_0086_snapshot s "
          "WHERE s.record_kind='delegation' AND s.delegation_id=d.id)"
        ))
      for statement in (
        "CREATE INDEX IF NOT EXISTS ix_chat_goals_completion_run_id "
        "ON chat_goals (completion_run_id)",
        "CREATE INDEX IF NOT EXISTS ix_delegations_goal_id ON delegations (goal_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_delegations_goal_root_task "
        "ON delegations (parent_root_run_id, goal_id, task_key) WHERE goal_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_delegations_no_goal_root_task "
        "ON delegations (parent_root_run_id, task_key) WHERE goal_id IS NULL",
      ):
        conn.execute(text(statement))
      conn.commit()
    except BaseException:
      conn.rollback()
      raise
    finally:
      if foreign_keys is not None:
        conn.exec_driver_sql(f"PRAGMA foreign_keys={int(foreign_keys)}")
        conn.commit()
def _add_chat_compaction_drafts(eng) -> None:
  """Keep explicit recovery progress separate from the live chat and session."""
  with eng.begin() as conn:
    conn.exec_driver_sql("""
      CREATE TABLE IF NOT EXISTS chat_compaction_drafts (
        id VARCHAR(64) PRIMARY KEY,
        chat_id VARCHAR(64) NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
        state JSON NOT NULL,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL
      )
    """)
    conn.exec_driver_sql(
      "CREATE INDEX IF NOT EXISTS ix_chat_compaction_drafts_chat_id "
      "ON chat_compaction_drafts(chat_id)"
    )


def _add_wait_result_receipts(eng) -> None:
  """Separate receipt from retirement without inventing old receiving runs."""
  from sqlalchemy import inspect, text

  inspector = inspect(eng)
  tables = set(inspector.get_table_names())
  with eng.begin() as conn:
    # Minimal historical databases may not have either table yet. Production
    # create_all owns missing tables; this migration upgrades existing ones.
    if "chat_runs" in tables:
      columns = {column["name"] for column in inspector.get_columns("chat_runs")}
      for name, sql_type in (
        ("admitted_wait_results_json", "JSON"),
        ("owner_superseded_by_run_id", "VARCHAR(64)"),
      ):
        if name not in columns:
          conn.execute(text(f"ALTER TABLE chat_runs ADD COLUMN {name} {sql_type}"))
    if "chat_waits" in tables:
      columns = {column["name"] for column in inspector.get_columns("chat_waits")}
      for name, sql_type in (
        ("result_disposition", "VARCHAR(32)"),
        ("result_disposed_at", "TIMESTAMP"),
        ("received_run_id", "VARCHAR(64)"),
      ):
        if name not in columns:
          conn.execute(text(f"ALTER TABLE chat_waits ADD COLUMN {name} {sql_type}"))
      # A timestamp previously meant either provider success, scheduling, or
      # Goal retirement. Preserve that uncertainty and suppress historic wakes.
      conn.execute(text("UPDATE chat_waits SET result_disposition='legacy_consumed', "
                        "result_disposed_at=resume_delivered_at "
                        "WHERE result_disposition IS NULL AND resume_delivered_at IS NOT NULL"))
      conn.execute(text("UPDATE chat_waits SET result_disposition='withdrawn', "
                        "result_disposed_at=cancelled_at "
                        "WHERE result_disposition IS NULL AND status='cancelled'"))


def _add_goal_dependencies(eng) -> None:
  """Create native Goal follows without converting legacy interest history.

  AgentWorkInterest has no durable acquisition or receiving-run identity.
  Even a persisted ``running`` source may be interrupted by startup recovery,
  so old interests must never become newly owed results during upgrade.
  """
  from sqlalchemy import inspect, text

  inspector = inspect(eng)
  tables = set(inspector.get_table_names())
  with eng.begin() as conn:
    if "chat_runs" in tables and "admitted_dependency_results_json" not in {
      col["name"] for col in inspector.get_columns("chat_runs")
    }:
      conn.execute(text("ALTER TABLE chat_runs ADD COLUMN admitted_dependency_results_json JSON"))
    if "agent_work_claims" in tables:
      columns = {col["name"] for col in inspector.get_columns("agent_work_claims")}
      if "acquisition_id" not in columns:
        conn.execute(text("ALTER TABLE agent_work_claims ADD COLUMN acquisition_id VARCHAR(64)"))
      for (claim_id,) in conn.execute(text(
        "SELECT id FROM agent_work_claims WHERE acquisition_id IS NULL"
      )):
        conn.execute(text(
          "UPDATE agent_work_claims SET acquisition_id=:acquisition_id "
          "WHERE id=:id AND acquisition_id IS NULL"
        ), {"id": claim_id, "acquisition_id": uuid.uuid4().hex})
      conn.execute(text("CREATE INDEX IF NOT EXISTS ix_agent_work_claims_acquisition_id "
                        "ON agent_work_claims (acquisition_id)"))

    conn.execute(text("""
      CREATE TABLE IF NOT EXISTS goal_dependencies (
        id VARCHAR(64) PRIMARY KEY,
        waiting_goal_id VARCHAR(64) NOT NULL,
        waiting_chat_id VARCHAR(64) NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
        created_by_run_id VARCHAR(64), task_id VARCHAR(64),
        target_kind VARCHAR(32) NOT NULL, target_key VARCHAR(160) NOT NULL,
        target_claim_id VARCHAR(64), target_acquisition_id VARCHAR(64),
        target_chat_id VARCHAR(64), target_question_id VARCHAR(64),
        outcome_json JSON, resolved_at TIMESTAMP,
        result_disposition VARCHAR(32), result_disposed_at TIMESTAMP,
        received_run_id VARCHAR(64), withdrawn_at TIMESTAMP,
        owner_suppressed_at TIMESTAMP, created_at TIMESTAMP NOT NULL,
        CONSTRAINT uq_goal_dependency_target UNIQUE (waiting_goal_id, target_key)
      )
    """))
    # create_all may have supplied the table already; repair partially created
    # draft schemas without changing any existing follow or legacy interest.
    if "goal_dependencies" in tables and "owner_suppressed_at" not in {
      col["name"] for col in inspector.get_columns("goal_dependencies")
    }:
      conn.execute(text(
        "ALTER TABLE goal_dependencies ADD COLUMN owner_suppressed_at TIMESTAMP"
      ))
    for name, columns in (
      ("ix_goal_dependencies_waiting_goal_id", "waiting_goal_id"),
      ("ix_goal_dependencies_waiting_chat_id", "waiting_chat_id"),
      ("ix_goal_dependencies_target_claim_id", "target_claim_id"),
      ("ix_goal_dependencies_owed", "waiting_goal_id, resolved_at, result_disposition"),
      ("ix_goal_dependencies_source", "target_kind, target_acquisition_id, resolved_at"),
    ):
      conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON goal_dependencies ({columns})"))


def _add_saved_decision_cards(eng) -> None:
  """Schema only: no ambiguous old cancellation or historical wakes invented."""
  from sqlalchemy import text
  with eng.begin() as conn:
    conn.execute(text("""
      CREATE TABLE IF NOT EXISTS saved_decision_cards (
        chat_id VARCHAR(64) NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
        question_id VARCHAR(64) NOT NULL,
        source_goal_id VARCHAR(64), family VARCHAR(16) NOT NULL,
        summary TEXT NOT NULL, outcome_json JSON, resolved_at TIMESTAMP,
        PRIMARY KEY (chat_id, question_id)
      )
    """))


def _add_transfer_notice_revision(eng) -> None:
  """Transfer identity must survive later completion/release revisions."""
  from sqlalchemy import inspect, text
  inspector = inspect(eng)
  if "agent_work_claims" not in inspector.get_table_names():
    return
  has_revision = "transfer_notice_revision" in {
    column["name"] for column in inspector.get_columns("agent_work_claims")
  }
  with eng.begin() as conn:
    if not has_revision:
      conn.execute(text("ALTER TABLE agent_work_claims ADD COLUMN transfer_notice_revision INTEGER"))
    # SQLite may retain the column after an interrupted backfill. Retry from
    # data state, preserving event identities already captured by this migration
    # or runtime transfers even when the claim revision has since advanced.
    # An open pending transfer has a known event revision. Do not guess one
    # from older settled rows whose later revisions erased that distinction.
    conn.execute(text(
      "UPDATE agent_work_claims SET transfer_notice_revision=revision "
      "WHERE transfer_notice_revision IS NULL AND previous_owner_chat_id IS NOT NULL "
      "AND completed_at IS NULL AND released_at IS NULL "
      "AND notification_revision < revision"
    ))


def _index_pending_goal_dependencies(eng) -> None:
  """Seek live claim sources and owed results without scanning follow history."""
  from sqlalchemy import text
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_goal_dependencies_pending_claims "
      "ON goal_dependencies (id) WHERE target_kind='claim_acquisition' "
      "AND resolved_at IS NULL AND result_disposition IS NULL "
      "AND withdrawn_at IS NULL AND owner_suppressed_at IS NULL"
    ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_goal_dependencies_pending_delivery "
      "ON goal_dependencies (waiting_chat_id, id) WHERE resolved_at IS NOT NULL "
      "AND result_disposition IS NULL AND withdrawn_at IS NULL "
      "AND owner_suppressed_at IS NULL"
    ))


def _retire_legacy_claim_notice_carriers(eng) -> None:
  """One-time retirement of proven terminal claim wakes, not peer receipts.

  A transfer can share the claim-notice kind, so only the current terminal
  revision is authoritative. Repeated execution is safe if ledger recording
  was interrupted after this transaction committed.
  """
  from sqlalchemy import JSON, bindparam, inspect, text

  # Partial historical schemas without these sources cannot hold old carriers.
  if not {"agent_work_claims", "agent_coordination_messages", "chats"} <= set(
      inspect(eng).get_table_names()):
    return

  with eng.begin() as conn:
    terminal = conn.execute(text(
      "SELECT n.id, n.to_chat_id, n.send_id, n.delivery, c.revision "
      "FROM agent_coordination_messages n JOIN agent_work_claims c "
      "ON n.from_run_id = ('work-claim:' || c.id) "
      "WHERE c.completed_at IS NOT NULL OR c.released_at IS NOT NULL"
    )).mappings().all()
    terminal_ids = set()
    chat_ids = set()
    for notice in terminal:
      if notice["send_id"] != f"revision:{notice['revision']}":
        continue
      terminal_ids.add(notice["id"])
      if notice["to_chat_id"]:
        chat_ids.add(notice["to_chat_id"])
      if notice["delivery"] == "interrupt":
        conn.execute(text(
          "UPDATE agent_coordination_messages SET delivery='next_turn' "
          "WHERE id=:id AND delivery='interrupt'"
        ), {"id": notice["id"]})

    # The saved note stays readable on the next authorized turn. Only its
    # stale wake reservation is removed; peer cursors are never advanced.
    update_pending = text(
      "UPDATE chats SET pending_messages=:pending WHERE id=:chat_id"
    ).bindparams(bindparam("pending", type_=JSON))
    for chat_id in chat_ids:
      pending = conn.execute(text(
        "SELECT pending_messages FROM chats WHERE id=:chat_id"
      ), {"chat_id": chat_id}).scalar_one_or_none()
      if isinstance(pending, str):
        pending = json.loads(pending)
      if not isinstance(pending, list) or not pending:
        continue
      saved = {row["id"]: row for row in conn.execute(text(
        "SELECT id, to_chat_id, delivery FROM agent_coordination_messages "
        "WHERE to_chat_id=:chat_id"
      ), {"chat_id": chat_id}).mappings()}

      def obsolete(message):
        if not isinstance(message, dict) or not (
          message.get("kind") == "peer_message" and message.get("hidden") is True
          and isinstance(message.get("peer_message_through"), dict)
        ):
          return False
        content = message.get("content")
        if not isinstance(content, str):
          return False
        _, marker, tail = content.partition("<agent_coordination>")
        if not marker:
          return False
        encoded, close, _ = tail.partition("</agent_coordination>")
        if not close:
          return False
        try:
          data = json.loads(encoded)
          entries = data["messages"]
        except (ValueError, TypeError, KeyError):
          return False
        if not isinstance(entries, list) or not entries or data.get("self_chat_id") != chat_id:
          return False
        ids = [item.get("id") for item in entries if isinstance(item, dict)]
        if len(ids) != len(entries) or any(not isinstance(value, str) for value in ids):
          return False
        if ids[-1] != message["peer_message_through"].get("id"):
          return False
        retired = False
        for identity in ids:
          note = saved.get(identity)
          if note is None or note["to_chat_id"] != chat_id:
            return False
          if identity in terminal_ids:
            retired = True
          elif note["delivery"] == "interrupt":
            return False
        return retired

      kept = [message for message in pending if not obsolete(message)]
      if len(kept) != len(pending):
        conn.execute(update_pending, {"chat_id": chat_id, "pending": kept})


def _enforce_unique_live_claim_follows(eng) -> None:
  """A Goal may have one live subscription to each claim acquisition."""
  from sqlalchemy import inspect, text

  if "goal_dependencies" not in inspect(eng).get_table_names():
    return
  live = ("target_kind = 'claim_acquisition' "
          "AND result_disposition IS NULL AND withdrawn_at IS NULL")
  with eng.begin() as conn:
    # Before this index only the owner fence prevented a second live follow
    # of one acquisition, so an owner database may already hold duplicates.
    # Keep one per Goal (an owed result first, then the newest) and withdraw
    # the rest exactly as Stop following would; never fail the upgrade.
    groups = conn.execute(text(
      "SELECT waiting_goal_id, target_acquisition_id FROM goal_dependencies "
      f"WHERE {live} GROUP BY waiting_goal_id, target_acquisition_id "
      "HAVING count(*) > 1"
    )).all()
    for goal_id, acquisition_id in groups:
      rows = conn.execute(text(
        "SELECT id FROM goal_dependencies "
        f"WHERE {live} AND waiting_goal_id = :goal AND target_acquisition_id = :acq "
        "ORDER BY CASE WHEN resolved_at IS NULL THEN 1 ELSE 0 END, created_at DESC, id DESC"
      ), {"goal": goal_id, "acq": acquisition_id}).scalars().all()
      for row_id in rows[1:]:
        conn.execute(text(
          "UPDATE goal_dependencies SET withdrawn_at = CURRENT_TIMESTAMP, "
          "result_disposition = 'withdrawn' WHERE id = :id"
        ), {"id": row_id})
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_dependencies_live_claim_acquisition "
      "ON goal_dependencies (waiting_goal_id, target_acquisition_id) "
      "WHERE target_kind = 'claim_acquisition' "
      "AND result_disposition IS NULL AND withdrawn_at IS NULL"
    ))


def _allow_core_contribution_review_runs(eng) -> None:
  """Allow app-less review runs without weakening app-scoped request identity."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "contribution_review_runs" not in inspector.get_table_names():
    return
  columns = {c["name"]: c for c in inspector.get_columns("contribution_review_runs")}
  needs_rebuild = (
    eng.dialect.name == "sqlite"
    and (not columns["app_id"]["nullable"] or not columns["app_nonce"]["nullable"])
  )
  if needs_rebuild:
    # SQLite cannot drop NOT NULL. Keep the original table definition and all
    # explicit indexes/triggers, changing only the two ownership columns.
    raw = eng.raw_connection()
    cursor = raw.cursor()
    foreign_keys = cursor.execute("PRAGMA foreign_keys").fetchone()[0]
    try:
      cursor.execute("PRAGMA foreign_keys=OFF")
      cursor.execute("BEGIN IMMEDIATE")
      original = cursor.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' "
        "AND name='contribution_review_runs'"
      ).fetchone()[0]
      changed = original
      for name, width in (("app_id", "INTEGER"), ("app_nonce", "VARCHAR(64)")):
        if columns[name]["nullable"]:
          continue
        changed, count = re.subn(
          rf'("{name}"|\b{name}\b)(\s+{re.escape(width)})\s+NOT\s+NULL',
          r'\1\2', changed, count=1, flags=re.IGNORECASE,
        )
        if count != 1:
          raise RuntimeError(f"Cannot identify review-run {name} column")
      objects = cursor.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name='contribution_review_runs' "
        "AND type IN ('index','trigger') AND sql IS NOT NULL"
      ).fetchall()
      names = ", ".join(
        '"' + row[1].replace('"', '""') + '"'
        for row in cursor.execute("PRAGMA table_info(contribution_review_runs)")
      )
      cursor.execute(
        "CREATE TABLE contribution_review_runs__core_0097 ("
        + changed.partition("(")[2]
      )
      cursor.execute(
        f"INSERT INTO contribution_review_runs__core_0097 ({names}) "
        f"SELECT {names} FROM contribution_review_runs"
      )
      cursor.execute("DROP TABLE contribution_review_runs")
      cursor.execute(
        "ALTER TABLE contribution_review_runs__core_0097 "
        "RENAME TO contribution_review_runs"
      )
      for (sql,) in objects:
        cursor.execute(sql)
      raw.commit()
    except BaseException:
      raw.rollback()
      raise
    finally:
      cursor.execute(f"PRAGMA foreign_keys={int(foreign_keys)}")
      cursor.close()
      raw.close()
  with eng.begin() as conn:
    if eng.dialect.name != "sqlite":
      for name in ("app_id", "app_nonce"):
        if not columns[name]["nullable"]:
          conn.execute(text(
            f"ALTER TABLE contribution_review_runs ALTER COLUMN {name} DROP NOT NULL"
          ))
    if "options_json" not in columns:
      conn.execute(text(
        "ALTER TABLE contribution_review_runs ADD COLUMN options_json JSON NULL"
      ))
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS uq_contribution_review_runs_core_request "
      "ON contribution_review_runs (owner_id, request_id) WHERE app_id IS NULL"
    ))


def _add_run_end_reason(eng) -> None:
  """Record why a run was interrupted; historical rows stay unexplained (NULL)."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  if "end_reason" not in {c["name"] for c in inspector.get_columns("chat_runs")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE chat_runs ADD COLUMN end_reason VARCHAR(32)"))


def _add_app_chat_scope_starts(eng) -> None:
  """Give each app's scoped first turn a durable identity outside its chat.

  Scoped chats created before this table are bound lazily by the next start or
  cancel of their scope, as ``POST /api/app-chats`` grouped chats are.
  """
  from sqlalchemy import text

  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS app_chat_scope_starts ("
      "app_id INTEGER NOT NULL REFERENCES apps(id), "
      "scope VARCHAR(160) NOT NULL, "
      "chat_id VARCHAR(64), "
      "cancelled_at TIMESTAMP, "
      "admitted_at TIMESTAMP, "
      "created_at TIMESTAMP NOT NULL, "
      "PRIMARY KEY (app_id, scope), "
      "CONSTRAINT ck_app_chat_scope_starts_outcome "
      "CHECK (chat_id IS NOT NULL OR cancelled_at IS NOT NULL), "
      "CONSTRAINT ck_app_chat_scope_starts_admitted "
      "CHECK (admitted_at IS NULL OR "
      "(chat_id IS NOT NULL AND cancelled_at IS NULL)))"
    ))


def _add_chat_branch_origin(eng) -> None:
  """Where a branched chat came from (``chat_branches``); NULL for every other chat."""
  from sqlalchemy import inspect as sa_inspect

  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  if "branch_origin" in {c["name"] for c in inspector.get_columns("chats")}:
    return
  with eng.begin() as connection:
    connection.exec_driver_sql("ALTER TABLE chats ADD COLUMN branch_origin JSON")


def _add_claim_revocation_outbox(eng) -> None:
  """Preserve every future transfer and recover the last known legacy notice.

  The old claim row cannot recover earlier overwritten recipients. Do not
  infer them, or treat settlement as a receipt for a pending transfer.
  """
  from sqlalchemy import inspect as sa_inspect, text
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS agent_work_claim_revocations ("
      "claim_id VARCHAR(64) NOT NULL REFERENCES agent_work_claims(id) ON DELETE CASCADE, "
      "revision INTEGER NOT NULL, acquisition_id VARCHAR(64), "
      "owner_id INTEGER NOT NULL REFERENCES owner(id) ON DELETE CASCADE, "
      "sender_chat_id VARCHAR(64) NOT NULL, recipient_chat_id VARCHAR(64) NOT NULL, "
      "body TEXT NOT NULL, created_at TIMESTAMP NOT NULL, "
      "outcome VARCHAR(32), closed_at TIMESTAMP, "
      "PRIMARY KEY (claim_id, revision))"
    ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_agent_work_claim_revocations_outcome "
      "ON agent_work_claim_revocations (outcome)"
    ))
  if "agent_work_claims" not in sa_inspect(eng).get_table_names():
    return
  with eng.begin() as conn:
    conn.execute(text(
      "INSERT INTO agent_work_claim_revocations "
      "(claim_id, revision, acquisition_id, owner_id, sender_chat_id, "
      "recipient_chat_id, body, created_at) "
      "SELECT c.id, c.transfer_notice_revision, c.acquisition_id, c.owner_id, "
      "c.owner_chat_id, c.previous_owner_chat_id, "
      "'Work claim ' || c.work_key || ' transferred to ' || c.owner_chat_id || "
      "': ' || COALESCE(c.takeover_reason, 'ownership changed'), c.updated_at "
      "FROM agent_work_claims c "
      "WHERE c.previous_owner_chat_id IS NOT NULL AND c.owner_chat_id IS NOT NULL "
      "AND c.transfer_notice_revision IS NOT NULL "
      "AND c.notification_revision < c.transfer_notice_revision "
      "AND NOT EXISTS (SELECT 1 FROM agent_work_claim_revocations r "
      "WHERE r.claim_id = c.id AND r.revision = c.transfer_notice_revision)"
    ))


def _widen_work_claim_text(eng) -> None:
  """Let work-claim summaries, takeover reasons and outcomes hold any length.

  SQLite does not enforce VARCHAR lengths, so only PostgreSQL changes. TEXT
  still reads and writes as before for a rolled-back release.
  """
  from sqlalchemy import inspect as sa_inspect, text
  if eng.dialect.name != "postgresql":
    return
  if "agent_work_claims" not in sa_inspect(eng).get_table_names():
    return
  with eng.begin() as conn:
    for column in ("summary", "takeover_reason", "outcome"):
      conn.execute(text(
        f"ALTER TABLE agent_work_claims ALTER COLUMN {column} TYPE TEXT"
      ))


def _add_shared_peer_note_bodies(eng) -> None:
  """Let one peer-note body be stored once and referenced by each recipient.

  Expand only: a new table and a nullable reference, so a release that knows
  neither reads every row's own body as before.
  """
  from sqlalchemy import inspect as sa_inspect, text
  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if "agent_coordination_messages" not in tables:
    return
  columns = {c["name"] for c in inspector.get_columns("agent_coordination_messages")}
  with eng.begin() as conn:
    if "agent_coordination_note_bodies" not in tables:
      conn.execute(text(
        "CREATE TABLE agent_coordination_note_bodies ("
        "id VARCHAR(64) NOT NULL PRIMARY KEY, body TEXT NOT NULL, "
        "created_at TIMESTAMP NOT NULL)"
      ))
    if "body_id" not in columns:
      conn.execute(text(
        "ALTER TABLE agent_coordination_messages ADD COLUMN body_id VARCHAR(64)"
      ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_agent_coordination_messages_body_id "
      "ON agent_coordination_messages (body_id)"
    ))


def _repair_claude_session_costs(eng) -> None:
  """Repair only historical costs whose token snapshots prove their scope.

  A row proves it when one model's counters advanced by exactly the turn's
  usage while the rest stayed put. Later rows of a proven session follow it
  when every counter and the total are non-decreasing and cover the turn.
  No transcript changes or provider-file reads. Preserve original totals and
  a labelled baseline in usage_json; ambiguous or old per-call data stays as is.
  The marker makes retry after a crash before the ledger insert idempotent.
  """
  import json
  from sqlalchemy import inspect as sa_inspect, text
  import math

  # Migration behavior is frozen here, not imported from mutable runtime code.
  def amount(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
      return None
    return float(value) if math.isfinite(value) and value >= 0 else None

  def snapshot(usage, cost):
    recorded = usage.get("provider_cost")
    if isinstance(recorded, dict) and recorded.get("scope") == "session":
      return amount(recorded.get("total_usd"))
    models = usage.get("provider_model_usage")
    if not isinstance(models, dict) or not models or amount(cost) is None:
      return None
    values = [amount(m.get("costUSD")) if isinstance(m, dict) else None
              for m in models.values()]
    if any(value is None for value in values):
      return None
    total = sum(values)
    return total if math.isclose(total, cost, rel_tol=1e-9, abs_tol=1e-9) else None

  fields = (("inputTokens", "input_tokens"), ("outputTokens", "output_tokens"),
            ("cacheReadInputTokens", "cache_read_input_tokens"),
            ("cacheCreationInputTokens", "cache_creation_input_tokens"))

  def baseline_basis(usage, previous_usage):
    models = usage.get("provider_model_usage") or {}
    current = usage.get("provider_usage") or {}
    previous = (previous_usage or {}).get("provider_model_usage") or {}
    if not all(isinstance(v, dict) for v in (models, current, previous)):
      return None
    if not all(isinstance(current.get(raw), int) and not isinstance(current[raw], bool)
               and current[raw] >= 0 for _, raw in fields):
      return None
    per_call = any(isinstance(model, dict) and all(
      model.get(key) == current[raw] for key, raw in fields
    ) for model in models.values())
    evidence_keys = ("costUSD",) + tuple(key for key, _ in fields)
    for name, model in models.items():
      before = previous.get(name)
      if isinstance(model, dict) and isinstance(before, dict) and all(
        isinstance(model.get(key), int) and isinstance(before.get(key), int)
        and model[key] - before[key] == current[raw] for key, raw in fields
      ):
        # A primary-model delta cannot justify subtracting other models' spend.
        # Require the rest of the breakdown to be unchanged; when both per-call
        # and cumulative interpretations fit, preserve the original record.
        if per_call:
          return None
        model_cost, before_cost = amount(model.get("costUSD")), amount(before.get("costUSD"))
        if models.keys() == previous.keys() and all(
          isinstance(other, dict) and isinstance(previous[other_name], dict)
          and all(other.get(key) == previous[other_name].get(key)
                  for key in evidence_keys)
          for other_name, other in models.items() if other_name != name
        ) and model_cost is not None and before_cost is not None and model_cost >= before_cost:
          return "previous"
        return None
    return "zero" if per_call else None

  def count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

  def counters(usage):
    models = (usage or {}).get("provider_model_usage")
    if not isinstance(models, dict) or not models:
      return None
    result = {}
    for name, model in models.items():
      values = tuple(count(model.get(key)) if isinstance(model, dict) else None
                     for key, _ in fields)
      if None in values:
        return None
      result[name] = values
    return result

  def covers_turn(usage, previous_usage):
    # Subagent requests and Claude Code's background calls add to model_usage
    # but not to the turn's main-loop usage, so cumulative counters only need
    # to cover it. Same rule as the live writer (app.claude_costs).
    now, before = counters(usage), counters(previous_usage)
    turn = usage.get("provider_usage")
    if now is None or before is None or not isinstance(turn, dict):
      return False
    own = tuple(count(turn.get(raw)) for _, raw in fields)
    if None in own or any(
      name not in now or any(a < b for a, b in zip(now[name], values))
      for name, values in before.items()
    ):
      return False
    zero = (0,) * len(fields)
    return any(
      all(a - b >= spent for a, b, spent in zip(values, before.get(name, zero), own))
      for name, values in now.items()
    )

  if "chat_runs" not in sa_inspect(eng).get_table_names():
    return
  columns = {column["name"] for column in sa_inspect(eng).get_columns("chat_runs")}
  if not {"id", "chat_id", "provider", "provider_session_id", "started_at",
          "cost_usd", "usage_json"}.issubset(columns):
    # Pre-telemetry tables have no cost evidence to repair. Their historical
    # migrations and the ordinary schema-readiness check still own upgrades.
    return
  previous_key = None
  previous_usage = None
  previous_total = None
  # The CLI only upgrades forward, so a session proven cumulative never goes
  # back to per-call totals. Later rows there need only consistent counters.
  proven_cumulative = False
  with eng.begin() as conn:
    rows = conn.execute(text(
      "SELECT id, chat_id, provider_session_id, cost_usd, usage_json "
      "FROM chat_runs WHERE provider = 'claude' "
      "AND provider_session_id IS NOT NULL "
      "ORDER BY chat_id, provider_session_id, started_at, id"
    )).mappings()
    for row in rows:
      key = (row["chat_id"], row["provider_session_id"])
      if key != previous_key:
        previous_usage = previous_total = None
        previous_key = key
        proven_cumulative = False
      try:
        usage = json.loads(row["usage_json"] or "null")
      except (TypeError, ValueError):
        usage = None
      if not isinstance(usage, dict):
        previous_usage = previous_total = None
        continue
      total = snapshot(usage, row["cost_usd"])
      basis = baseline_basis(usage, previous_usage)
      if basis is None and proven_cumulative and covers_turn(usage, previous_usage):
        basis = "previous"
      if total is not None and "provider_cost" not in usage:
        baseline = previous_total if basis == "previous" else 0.0
        cost = (max(0.0, total - baseline) if basis is not None
                and baseline is not None and total >= baseline else None)
        if cost is not None:
          usage["provider_cost"] = {
            "scope": "session", "total_usd": total,
            "baseline_usd": baseline, "historical_repair": True,
          }
          conn.execute(text(
            "UPDATE chat_runs SET cost_usd = :cost, usage_json = :usage "
            "WHERE id = :id"
          ), {"id": row["id"], "cost": cost, "usage": json.dumps(usage)})
          proven_cumulative = proven_cumulative or basis == "previous"
      previous_usage, previous_total = usage, total


def _add_autopilot_push_mode(eng) -> None:
  """Every existing follow-up grant keeps pushing by itself ("auto")."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "contribution_autopilot" not in inspector.get_table_names():
    return
  columns = {c["name"] for c in inspector.get_columns("contribution_autopilot")}
  if "push_mode" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE contribution_autopilot "
        "ADD COLUMN push_mode VARCHAR(8) NOT NULL DEFAULT 'auto'"
      ))


def _add_browser_grant_full_access(eng) -> None:
  """Per-recipient Full access for shared browser grants; existing grants stay off."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "browser_access_grants" not in inspector.get_table_names():
    return
  if "full_access" not in {c["name"] for c in inspector.get_columns("browser_access_grants")}:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE browser_access_grants ADD COLUMN full_access BOOLEAN NOT NULL DEFAULT 0"
      ))


def _add_app_install_ids(eng) -> None:
  """Give every app row its own never-changing installation id.

  Each existing row, a trashed one included, gets a fresh random value; a
  retry after a crash fills only the rows still without one. The key vault
  adopts these ids for its existing grants at the server's next start.
  """
  from sqlalchemy import inspect as sa_inspect, text

  if "install_id" not in {c["name"] for c in sa_inspect(eng).get_columns("apps")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE apps ADD COLUMN install_id VARCHAR(32)"))
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE UNIQUE INDEX IF NOT EXISTS ix_apps_install_id ON apps (install_id)"
    ))
    missing = conn.execute(text("SELECT id FROM apps WHERE install_id IS NULL")).scalars().all()
    for app_id in missing:
      conn.execute(
        text("UPDATE apps SET install_id = :install WHERE id = :id"),
        {"install": secrets.token_hex(16), "id": app_id},
      )


def _add_chat_pending_revision(eng) -> None:
  """Order queue snapshots: every existing chat's queue starts at revision 0."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  if "pending_revision" not in {c["name"] for c in inspector.get_columns("chats")}:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE chats ADD COLUMN pending_revision INTEGER NOT NULL DEFAULT 0"
      ))


def _add_channel_feeds(eng) -> None:
  """Choose what reaches an outside channel: notification copies, posts, or both.

  Every existing channel was made to copy notifications and keeps doing so;
  on-demand posts start off until the owner allows them.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "notification_channels" not in inspector.get_table_names():
    return
  columns = {c["name"] for c in inspector.get_columns("notification_channels")}
  with eng.begin() as conn:
    if "copy_notifications" not in columns:
      conn.execute(text(
        "ALTER TABLE notification_channels ADD COLUMN copy_notifications "
        "BOOLEAN NOT NULL DEFAULT 1"
      ))
    if "accept_posts" not in columns:
      conn.execute(text(
        "ALTER TABLE notification_channels ADD COLUMN accept_posts "
        "BOOLEAN NOT NULL DEFAULT 0"
      ))

def _add_claim_work_report(eng) -> None:
  """Keep legacy evidence unchanged; only new reports have reader summaries."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "agent_work_claims" not in inspector.get_table_names():
    return
  if "work_report" not in {c["name"] for c in inspector.get_columns("agent_work_claims")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE agent_work_claims ADD COLUMN work_report JSON"))


def _add_project_trust_and_repository(eng) -> None:
  """Keep a project that has been shared confined until the owner trusts it
  again, and pin the GitHub repository its owner chose.

  ``trusted_at`` starts empty: every project with a member, current or past,
  stays confined until its owner trusts it again. A repository imported from
  GitHub already recorded its owner/name when it was imported, so that becomes
  its pinned repository; a repository connected later is pinned when the owner
  next connects it."""
  from sqlalchemy import inspect as sa_inspect, text

  # GitHub's owner/name form, as imports validated it.
  slug_form = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?/"
    r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?$"
  )
  inspector = sa_inspect(eng)
  if "projects" not in inspector.get_table_names():
    return
  columns = {c["name"] for c in inspector.get_columns("projects")}
  with eng.begin() as conn:
    if "trusted_at" not in columns:
      conn.execute(text("ALTER TABLE projects ADD COLUMN trusted_at TIMESTAMP"))
    if "github_repository" not in columns:
      conn.execute(text("ALTER TABLE projects ADD COLUMN github_repository VARCHAR(256)"))
    rows = conn.execute(text(
      "SELECT id, template_snapshot_json FROM projects "
      "WHERE project_type = 'github:repository' AND github_repository IS NULL"
    )).all()
    for project_id, raw in rows:
      try:
        template = json.loads(raw) if isinstance(raw, str) else raw
      except (TypeError, ValueError):
        continue
      repository = template.get("repository") if isinstance(template, dict) else None
      slug = repository.get("slug") if isinstance(repository, dict) else None
      if isinstance(slug, str) and slug_form.fullmatch(slug):
        conn.execute(text(
          "UPDATE projects SET github_repository = :slug WHERE id = :id"
        ), {"id": project_id, "slug": slug})

def _add_project_change_base_revision(eng) -> None:
  """Change rows name the revision a write replaced; older rows stay NULL."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "project_changes" not in inspector.get_table_names():
    return
  if "base_revision" not in {c["name"] for c in inspector.get_columns("project_changes")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE project_changes ADD COLUMN base_revision VARCHAR(64)"))


def _add_live_copy_columns(eng) -> None:
  """Live copies: change rows name their write-path transaction and what an
  edit was typed on when the writer combined it with a newer save first;
  members name the @handle they joined by; a received invitation says
  whether it works in a live copy. Older rows: NULL or false."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  wanted = {
    "project_changes": (("txn_id", "VARCHAR(64)"), ("opened_revision", "VARCHAR(64)")),
    "project_members": (("handle", "VARCHAR(32)"),),
    "received_project_invites": (("live_copy", "BOOLEAN NOT NULL DEFAULT 0"),),
  }
  with eng.begin() as conn:
    for table, columns in wanted.items():
      if table not in tables:
        continue
      have = {c["name"] for c in inspector.get_columns(table)}
      for name, kind in columns:
        if name not in have:
          conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {kind}"))
    if "project_changes" in tables:
      conn.execute(text("CREATE INDEX IF NOT EXISTS ix_project_changes_txn_id ON project_changes (txn_id)"))


def _add_owner_block_projection(eng) -> None:
  """Existing chats and secure receipts gain durable owner projection state.

  The owner_input_requests table is new in this proposal, so create_all
  supplies its shown-spec columns; the pre-existing chats and secure-receipt
  tables need additive upgrades. Safe to retry after an interrupted migration.
  """
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if "chats" not in tables:
    return
  have = {column["name"] for column in inspector.get_columns("chats")}
  receipt_columns = ({column["name"] for column in inspector.get_columns("saved_secure_inputs")}
                     if "saved_secure_inputs" in tables else set())
  with eng.begin() as conn:
    if "saved_secure_inputs" in tables and "settlement_json" not in receipt_columns:
      conn.execute(text("ALTER TABLE saved_secure_inputs ADD COLUMN settlement_json JSON"))
    if "owner_block_run_id" not in have:
      conn.execute(text("ALTER TABLE chats ADD COLUMN owner_block_run_id VARCHAR(64)"))
    if "owner_requests_version" not in have:
      conn.execute(text("ALTER TABLE chats ADD COLUMN owner_requests_version INTEGER NOT NULL DEFAULT 0"))


def _add_autopilot_owner_choices(eng) -> None:
  """Room for the owner's answers to a hand-back; every existing grant has none."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "contribution_autopilot" not in inspector.get_table_names():
    return
  columns = {c["name"] for c in inspector.get_columns("contribution_autopilot")}
  if "owner_choices_json" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE contribution_autopilot ADD COLUMN owner_choices_json JSON"
      ))


def _let_project_members_embed_chats(eng) -> None:
  """Chat embed grants may name a project member instead of an app: the
  app columns become optional and the member columns appear. Its rows are
  short-lived embed sessions, so the table is rebuilt empty rather than
  copied; an open embedded chat simply authorizes again."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chat_embed_grants" not in set(inspector.get_table_names()):
    return
  if "project_member_id" in {c["name"] for c in inspector.get_columns("chat_embed_grants")}:
    return
  key = "SERIAL PRIMARY KEY" if eng.dialect.name == "postgresql" else "INTEGER PRIMARY KEY AUTOINCREMENT"
  with eng.begin() as conn:
    conn.execute(text("DROP TABLE chat_embed_grants"))
    conn.execute(text(
      "CREATE TABLE chat_embed_grants ("
      f"id {key}, "
      "token_hash VARCHAR(64) NOT NULL, "
      "app_id INTEGER REFERENCES apps (id), "
      "app_nonce VARCHAR(64), "
      "project_member_id VARCHAR(64) REFERENCES project_members (id) ON DELETE CASCADE, "
      "chat_id VARCHAR(64) NOT NULL REFERENCES chats (id), "
      "instance_id VARCHAR(160) NOT NULL, "
      "owner_epoch INTEGER NOT NULL, "
      "browser_grant_id VARCHAR(64), "
      "browser_session_id VARCHAR(64), "
      "role VARCHAR(32) NOT NULL, "
      "operations_json JSON NOT NULL, "
      "created_at TIMESTAMP NOT NULL, "
      "expires_at TIMESTAMP NOT NULL, "
      "consumed_at TIMESTAMP, "
      "session_id VARCHAR(64), "
      "session_expires_at TIMESTAMP, "
      "revoked_at TIMESTAMP)"
    ))
    for column, unique in (
      ("token_hash", True), ("session_id", True), ("app_id", False),
      ("project_member_id", False), ("chat_id", False), ("instance_id", False),
      ("expires_at", False), ("session_expires_at", False), ("revoked_at", False),
    ):
      conn.execute(text(
        f"CREATE {'UNIQUE ' if unique else ''}INDEX ix_chat_embed_grants_{column} "
        f"ON chat_embed_grants ({column})"
      ))


def _add_chat_agent_access(eng) -> None:
  """Let an app start one chat with narrower access; existing chats keep their app's."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  if "agent_access" not in {c["name"] for c in inspector.get_columns("chats")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE chats ADD COLUMN agent_access JSON NULL"))


def _seed_historical_session_links(eng) -> None:
  """Link each chat's current provider session to its chat, once.

  Releases before ``chat_session_links`` kept only ``chats.session_id``; the
  runners record every later sighting themselves, so this seeding is
  upgrade-only. It used to rescan every chat on each boot, and in SQLite
  reading ``provider``/``session_id`` walks each row's whole transcript
  overflow chain first. Existing links always win; a pair several chats claim
  is ambiguous and stays unlinked. NOT EXISTS makes a retry after a crash
  before the ledger insert add nothing twice.
  """
  from sqlalchemy import inspect as sa_inspect, text

  if not {"chats", "chat_session_links"} <= set(sa_inspect(eng).get_table_names()):
    return
  with eng.begin() as conn:
    added = conn.execute(text(
      "INSERT INTO chat_session_links "
      "(provider, session_id, chat_id, first_seen_at, last_seen_at) "
      "SELECT c.provider, c.session_id, MIN(c.id), :now, :now FROM chats c "
      "WHERE c.provider IS NOT NULL AND c.provider <> '' "
      "AND c.session_id IS NOT NULL AND c.session_id <> '' "
      "AND NOT EXISTS (SELECT 1 FROM chat_session_links l "
      "WHERE l.provider = c.provider AND l.session_id = c.session_id) "
      "GROUP BY c.provider, c.session_id HAVING COUNT(*) = 1"
    ), {"now": datetime.now(UTC).replace(tzinfo=None)}).rowcount
  if added:
    logging.getLogger(__name__).info(
      "seeded %s historical chat session link(s)", added,
    )


def _add_chat_unsnapshotted_prompt_index(eng) -> None:
  """Let boot find chats without a prompt snapshot without reading transcripts.

  Every boot looks for started chats still lacking a system-prompt snapshot
  (``system_prompts.backfill_started_chat_prompt_snapshots``). Without an
  index SQLite visits every chat row's page, from a cold disk on each restart.
  This partial index holds only unsnapshotted chats (normally empty drafts) in
  the sweep's order. Other databases need no such index; it is only an
  optimization, so a schema lacking a column skips it.
  """
  from sqlalchemy import inspect as sa_inspect, text

  if eng.dialect.name != "sqlite":
    return
  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  columns = {c["name"] for c in inspector.get_columns("chats")}
  if not {"id", "created_at", "system_prompt_snapshot_id"} <= columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_chats_prompt_unsnapshotted "
      "ON chats (created_at, id) WHERE system_prompt_snapshot_id IS NULL"
    ))


def _add_app_chat_list_covering_index(eng) -> None:
  """Serve an app's chat list (``GET /api/app-chats``) from an index.

  SQLite stores each row's transcript JSON inline, before the columns that
  list reads, so reading them from the rows walks every chat's whole history;
  an app that owns a thousand chats read tens of MiB per call. The index leads
  with the list's own filter and covers every column it projects. Other
  databases store large values out of line and need no such index; the index
  is only an optimization, so a schema lacking a column skips it.
  """
  from sqlalchemy import inspect as sa_inspect, text

  covered = (
    "created_by_app_id", "deleted_at", "id", "title", "title_locked",
    "created_at", "updated_at", "activity_at", "has_messages",
    "pending_question_id", "provider", "agent_settings_json", "agent_access",
  )
  if eng.dialect.name != "sqlite":
    return
  inspector = sa_inspect(eng)
  if "chats" not in inspector.get_table_names():
    return
  if not set(covered) <= {c["name"] for c in inspector.get_columns("chats")}:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_chats_app_list "
      f"ON chats ({', '.join(covered)})"
    ))


def _retire_transcript_mirror(eng) -> None:
  """Release 2 of per-message transcript storage: drop ``chats.messages``.

  0087 made message rows the authority and kept the previous release's
  whole-transcript column as a mirror the commit hook rewrote on every
  transcript change (TRANSCRIPT_STORAGE_DESIGN.md). This contraction, in
  three steps, each resumable after an interruption:

  1. Convert every chat still without a conversion marker (the previous
     release wrote it last), one chat per transaction, exactly as release 1's
     ``transcript_rows.convert``: the rows become the decoded legacy list and
     are read back and compared before the marker is written; bytes that are
     not a message list keep their exact copy in ``chat_transcript_damage``
     and the rows hold the visible recovery placeholder. Refuses before
     converting anything when the data disk cannot hold the new rows.
  2. In one write transaction, check that every chat's rows reproduce its
     legacy value (byte-exact, or the same JSON once decoded). A value they do
     not reproduce is kept in ``chat_transcript_damage`` before anything is
     dropped, so no stored transcript byte is lost.
  3. In that same transaction: drop the change-detection trigger, the
     conversion markers and the pre-rows search index, recreate
     ``chats_deleted`` without them, drop the column and set ``has_messages``
     from the rows. The column only disappears together with its markers, so
     no committed state lets the previous release read an emptied value.
     Freed pages are not zeroed through the WAL (``secure_delete=FAST``), so
     this transaction writes a few pages per thousand freed, not the column.

  Release 1 serves a database without the column from its rows alone
  (``legacy_present``), so rolling back one release stays safe. A release
  before 0087 maps the column and refuses this database at its own schema
  check. Dropping the column frees its pages for reuse inside the file; the
  file shrinks only after a VACUUM, which this does not run.
  """
  import shutil
  from datetime import UTC, datetime

  if eng.dialect.name != "sqlite":
    return  # Transcript rows are SQLite-only (0087 refuses anything else).
  null_value = "The stored transcript is JSON null"
  placeholder = [{
    "role": "assistant",
    "content": "This chat's stored transcript is damaged. "
               "Its original bytes have been preserved for recovery.",
    "blocks": [{"type": "text",
                "content": "Damaged transcript — original preserved for recovery."}],
    "transcript_damage": True,
  }]
  # transcript_rows' flags and its projection when this migration was written.
  hidden_flag, goal_flag, prose_flag, derived_cid_flag = 8, 16, 32, 64
  edit_preview_flag, attachments_flag, side_question_flag = 1, 128, 256
  goal_tools = ("mobius_control:update_goal", "mcp__mobius_control__update_goal")

  def parse(raw: bytes):
    try:
      messages = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
      return placeholder, f"The stored transcript is not valid JSON: {exc}"
    if messages is None:
      return [], null_value
    if not isinstance(messages, list):
      return placeholder, "The stored transcript is not a message list"
    return messages, None

  def projected(body) -> tuple:
    if not isinstance(body, dict):
      return None, None, None, None, None, 0
    hidden = bool(body.get("hidden"))
    flags = hidden_flag if hidden else 0
    if body.get("attachments"):
      flags |= attachments_flag
    blocks = body.get("blocks")
    for block in blocks if isinstance(blocks, list) else []:
      if not isinstance(block, dict):
        continue
      if block.get("attachments"):
        flags |= attachments_flag
      if block.get("type") == "tool" and isinstance(block.get("edit_preview"), dict):
        flags |= edit_preview_flag
      tool = block.get("tool")
      if block.get("type") == "tool" and isinstance(tool, str) and tool in goal_tools:
        flags |= goal_flag
    if body.get("kind") == "side_question" and body.get("delivered_to_agent") is not True:
      flags |= side_question_flag
    role = body.get("role") if isinstance(body.get("role"), str) else None
    content = body.get("content")
    if not hidden and role in ("user", "assistant") and isinstance(content, str) and content.strip():
      flags |= prose_flag
    client_id = body.get("cid") or None
    if client_id is None and role == "user" and body.get("ts") is not None:
      client_id = f"legacy-{body['ts']}"
    if client_id is not None and not body.get("cid"):
      flags |= derived_cid_flag
    message_id = body.get("id")
    encoded = lambda value: None if value is None else json.dumps(value)
    return (None if message_id is None else json.dumps(str(message_id)), encoded(message_id),
            encoded(client_id), role, encoded(body.get("ts")), flags)

  def bodies(cursor, chat_id: str) -> list[str]:
    return [body for (body,) in cursor.execute(
      "SELECT body FROM chat_messages WHERE chat_id = ? ORDER BY seq", (chat_id,),
    )]

  def preserve(cursor, chat_id: str, raw: bytes, error: str) -> None:
    kept = cursor.execute(
      "SELECT 1 FROM chat_transcript_damage WHERE chat_id = ? AND raw = ?", (chat_id, raw),
    ).fetchone()
    if kept is None:
      cursor.execute(
        "INSERT INTO chat_transcript_damage (chat_id, raw, error, recorded_at) "
        "VALUES (?, ?, ?, ?)",
        (chat_id, raw, error, datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ")),
      )

  raw_connection = eng.raw_connection()
  cursor = raw_connection.cursor()
  try:
    tables = {name for (name,) in cursor.execute(
      "SELECT name FROM sqlite_master WHERE type = 'table'"
    )}
    if "chats" not in tables or "chat_messages" not in tables:
      return
    legacy = "messages" in {row[1] for row in cursor.execute("PRAGMA table_info(chats)")}
    unconverted = (
      "SELECT c.id FROM chats c WHERE NOT EXISTS "
      "(SELECT 1 FROM chat_transcript_state s WHERE s.chat_id = c.id)"
    )
    if legacy:
      pending = cursor.execute(
        "SELECT COALESCE(SUM(length(CAST(c.messages AS BLOB))), 0) FROM chats c "
        f"WHERE c.id IN ({unconverted})"
      ).fetchone()[0]
      if pending:
        path = next((file for _seq, name, file in cursor.execute("PRAGMA database_list")
                     if name == "main"), "")
        free = shutil.disk_usage(os.path.dirname(path) or ".").free if path else None
        # Rows, search entries and indexes measured 1.09x the legacy bytes.
        needed = pending * 5 // 4 + 64 * 1024 * 1024
        if free is not None and free < needed:
          raise RuntimeError(
            "transcript_conversion_incomplete: converting the remaining chats needs "
            f"about {needed // 1_000_000} MB free on the data disk, {free // 1_000_000} MB "
            "is free; nothing was changed. Free space, then restart."
          )
      after = ""
      while True:
        row = cursor.execute(unconverted + " AND c.id > ? ORDER BY c.id LIMIT 1", (after,)).fetchone()
        if row is None:
          break
        after = row[0]
        cursor.execute("BEGIN IMMEDIATE")
        try:
          stored = cursor.execute(
            "SELECT CAST(c.messages AS BLOB) FROM chats c WHERE c.id = ? AND NOT EXISTS "
            "(SELECT 1 FROM chat_transcript_state s WHERE s.chat_id = c.id)", (after,),
          ).fetchone()
          if stored is None:
            raw_connection.rollback()
            continue
          raw = bytes(stored[0] or b"")
          messages, error = parse(raw)
          cursor.execute("DELETE FROM chat_messages WHERE chat_id = ?", (after,))
          cursor.executemany(
            "INSERT INTO chat_messages (chat_id, seq, message_key, message_id, client_id, "
            "role, ts, flags, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(after, seq, *projected(body), json.dumps(body)) for seq, body in enumerate(messages)],
          )
          if bodies(cursor, after) != [json.dumps(body) for body in messages]:
            raise RuntimeError(f"transcript conversion of chat {after} did not read back exactly")
          if error is not None and error != null_value:
            preserve(cursor, after, raw, error)
          # has_messages follows below, once the row is small: updating it
          # here would rewrite this chat's whole legacy value.
          cursor.execute("INSERT INTO chat_transcript_state (chat_id) VALUES (?)", (after,))
          raw_connection.commit()
        except BaseException:
          raw_connection.rollback()
          raise

    # This build zeroes every freed page (SECURE_DELETE), which would write
    # the whole retired column through the WAL once more in one transaction:
    # about the column's size of extra disk at the worst moment. FAST still
    # zeroes deleted content in pages it writes anyway, and every freed
    # transcript byte also lives on in the chat's rows.
    secure_delete = cursor.execute("PRAGMA secure_delete").fetchone()[0]
    cursor.execute("PRAGMA secure_delete = FAST")
    try:
      cursor.execute("BEGIN IMMEDIATE")
      if legacy:
        if cursor.execute(unconverted + " LIMIT 1").fetchone() is not None:
          raise RuntimeError(
            "transcript_conversion_incomplete: a chat was written without rows "
            "during the contraction; restart to convert it"
          )
        for (chat_id,) in cursor.execute("SELECT id FROM chats ORDER BY id").fetchall():
          raw = bytes(cursor.execute(
            "SELECT CAST(messages AS BLOB) FROM chats WHERE id = ?", (chat_id,),
          ).fetchone()[0] or b"")
          joined = "[" + ", ".join(bodies(cursor, chat_id)) + "]"
          if raw == joined.encode():
            continue
          try:
            decoded = json.loads(raw)
          except (ValueError, UnicodeError):
            decoded = raw  # Bytes never encode equal to the joined rows.
          try:
            same = json.dumps([] if decoded is None else decoded) == joined
          except TypeError:
            same = False
          if not same:
            preserve(cursor, chat_id, raw,
                     "chats.messages differed from the chat's message rows when it was retired")
      cursor.execute("DROP TRIGGER IF EXISTS chats_messages_written")
      # Recreated first: dropping the column re-checks every trigger on chats.
      cursor.execute("DROP TRIGGER IF EXISTS chats_deleted")
      cursor.execute(
        "CREATE TRIGGER chats_deleted AFTER DELETE ON chats BEGIN "
        "DELETE FROM chat_messages WHERE chat_id = OLD.id; "
        "DELETE FROM chat_search_entries WHERE chat_id = OLD.id; "
        "DELETE FROM chat_transcript_damage WHERE chat_id = OLD.id; END"
      )
      for statement in (
        "DROP TRIGGER IF EXISTS chat_search_docs_ai",
        "DROP TRIGGER IF EXISTS chat_search_docs_ad",
        "DROP TABLE IF EXISTS chat_search_fts",
        "DROP TABLE IF EXISTS chat_search_docs",
        "DROP TABLE IF EXISTS chat_search_state",
        "DROP TABLE IF EXISTS chat_transcript_state",
      ):
        cursor.execute(statement)
      if legacy:
        cursor.execute("ALTER TABLE chats DROP COLUMN messages")
        cursor.execute(
          "UPDATE chats SET has_messages = EXISTS "
          "(SELECT 1 FROM chat_messages m WHERE m.chat_id = chats.id) "
          "WHERE has_messages IS NOT EXISTS "
          "(SELECT 1 FROM chat_messages m WHERE m.chat_id = chats.id)"
        )
      raw_connection.commit()
    except BaseException:
      raw_connection.rollback()
      raise
    finally:
      cursor.execute(f"PRAGMA secure_delete = {int(secure_delete)}")
  finally:
    cursor.close()
    raw_connection.close()


def _add_received_invite_remote_project(eng) -> None:
  """A received invitation says whether its project is opened from the
  inviting Möbius with nothing copied. Older rows: false."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "received_project_invites" not in set(inspector.get_table_names()):
    return
  have = {c["name"] for c in inspector.get_columns("received_project_invites")}
  if "remote_project" not in have:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE received_project_invites "
        "ADD COLUMN remote_project BOOLEAN NOT NULL DEFAULT 0"
      ))


def _add_project_member_relay(eng) -> None:
  """A project member may name their own Möbius as the model relay for
  their runs: where it relays and the secret it gave this one
  (``agent_relay``). Older rows: none."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "project_members" not in set(inspector.get_table_names()):
    return
  have = {c["name"] for c in inspector.get_columns("project_members")}
  with eng.begin() as conn:
    if "relay_url" not in have:
      conn.execute(text("ALTER TABLE project_members ADD COLUMN relay_url VARCHAR(512)"))
    if "relay_secret_sealed" not in have:
      conn.execute(text("ALTER TABLE project_members ADD COLUMN relay_secret_sealed TEXT"))


def _add_delegation_stop_boundary(eng) -> None:
  """Helpers recorded before Stop boundaries existed have none."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "delegations" not in inspector.get_table_names():
    return
  columns = {c["name"] for c in inspector.get_columns("delegations")}
  if "stop_boundary_run_id" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE delegations ADD COLUMN stop_boundary_run_id VARCHAR(64)"
      ))


def _add_delegation_stop_resume(eng) -> None:
  """No answer recorded before this column existed resumes a stopped helper."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "delegations" not in inspector.get_table_names():
    return
  columns = {c["name"] for c in inspector.get_columns("delegations")}
  if "stop_resume_question_id" not in columns:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE delegations ADD COLUMN stop_resume_question_id VARCHAR(64)"
      ))


def _add_text_sessions(eng) -> None:
  """Co-editing sessions keep their accepted typing and where they last wrote
  the file, so a restart loses nothing (``text_sessions``)."""
  from sqlalchemy import inspect as sa_inspect, text

  if "projects" not in sa_inspect(eng).get_table_names():
    return
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS text_session_checkpoints ("
      "project_id VARCHAR(64) NOT NULL REFERENCES projects(id) ON DELETE CASCADE, "
      "path VARCHAR(2048) NOT NULL, revision VARCHAR(64), version INTEGER NOT NULL, "
      "updated_at DATETIME NOT NULL, PRIMARY KEY (project_id, path))"
    ))
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS text_session_updates ("
      "id INTEGER NOT NULL PRIMARY KEY, "
      "project_id VARCHAR(64) NOT NULL REFERENCES projects(id) ON DELETE CASCADE, "
      "path VARCHAR(2048) NOT NULL, version INTEGER NOT NULL, client_id VARCHAR(64) NOT NULL, "
      "changes TEXT NOT NULL, actor_key VARCHAR(72) NOT NULL, display_name VARCHAR(256) NOT NULL, "
      "created_at DATETIME NOT NULL, "
      "CONSTRAINT uq_text_session_update_version UNIQUE (project_id, path, version))"
    ))
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_text_session_updates_project_id "
      "ON text_session_updates (project_id)"
    ))


def _one_member_role(eng) -> None:
  """Every member of a shared project is one kind of member, stored as
  ``maintainer`` (routes/projects ``MEMBER_ROLE``): viewer and editor members,
  and invitations not yet used, move to it. Idempotent."""
  from sqlalchemy import inspect as sa_inspect, text

  tables = set(sa_inspect(eng).get_table_names())
  with eng.begin() as conn:
    for table in ("project_members", "project_invites"):
      if table in tables:
        conn.execute(text(
          f"UPDATE {table} SET role = 'maintainer' WHERE role IN ('viewer', 'editor')"
        ))


def _add_peer_note_project_audience(eng) -> None:
  """A direct peer note records the Project it was sent within; notes sent
  before keep none and stay out of shared Project views. Idempotent."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "agent_coordination_messages" not in set(inspector.get_table_names()):
    return
  columns = {c["name"] for c in inspector.get_columns("agent_coordination_messages")}
  if "audience_project_id" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "ALTER TABLE agent_coordination_messages ADD COLUMN audience_project_id VARCHAR(64)"
    ))


def _index_chat_run_end_time(eng) -> None:
  """Find the most recent turn end without scanning the full history."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if not inspector.has_table("chat_runs"):
    return
  if "ended_at" not in {col["name"] for col in inspector.get_columns("chat_runs")}:
    return
  with eng.begin() as conn:
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_runs_ended_at ON chat_runs (ended_at)"))


def _add_chat_run_lifecycle_snapshot_index(eng) -> None:
  """Let boot compare chat runs with their lifecycle cursor without row reads.

  ``agent_lifecycle.reconcile_run_updates`` scans every ``chat_runs`` row for
  five small columns that SQLite stores after the row's large ``usage_json``,
  so a cold restart read each row and its overflow pages (about 4,500 pages,
  seconds on a small volume). This covering index holds exactly those columns
  and the run id, so the scan reads only the index. The overflow layout is
  SQLite's; other databases need no such index, and a schema lacking a column
  skips it.
  """
  from sqlalchemy import inspect as sa_inspect, text

  if eng.dialect.name != "sqlite":
    return
  inspector = sa_inspect(eng)
  if "chat_runs" not in inspector.get_table_names():
    return
  columns = {c["name"] for c in inspector.get_columns("chat_runs")}
  if not {"id", "chat_id", "provider", "status", "started_at", "ended_at"} <= columns:
    return
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE INDEX IF NOT EXISTS ix_chat_runs_lifecycle_snapshot "
      "ON chat_runs (id, chat_id, provider, status, started_at, ended_at)"
    ))


def _add_owner_input_muted_revision(eng) -> None:
  """Move the owner's mute out of the shown spec into its own column.

  A mute was ``shown_spec_json._muted_revision``; the projection matched it
  against ``shown_revision`` in Python after loading every shown spec. The
  column keeps the same value, so a request muted before this migration stays
  muted at the revision it was muted at, and every reader filters it in SQL.
  The old key is left in the JSON, unread.

  The copy runs only in the pass that adds the column (SQLite DDL commits
  with it). A database that already has the column has been copied, or was
  created with it, so a later pass never mutes again what the owner unmuted.
  """
  from sqlalchemy import inspect as sa_inspect, text

  if "owner_input_requests" not in set(sa_inspect(eng).get_table_names()):
    return
  columns = {column["name"] for column in sa_inspect(eng).get_columns("owner_input_requests")}
  if "muted_revision" in columns:
    return
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE owner_input_requests ADD COLUMN muted_revision INTEGER"))
    if "shown_spec_json" not in columns:
      return
    rows = conn.execute(text(
      "SELECT id, shown_spec_json FROM owner_input_requests "
      "WHERE status = 'open' AND shown_spec_json IS NOT NULL"
    )).all()
    for request_id, raw in rows:
      spec = raw
      if isinstance(raw, (str, bytes)):
        try:
          spec = json.loads(raw)
        except ValueError:
          continue
      muted = spec.get("_muted_revision") if isinstance(spec, dict) else None
      if isinstance(muted, int) and not isinstance(muted, bool):
        conn.execute(text(
          "UPDATE owner_input_requests SET muted_revision = :muted WHERE id = :id"
        ), {"muted": muted, "id": request_id})


def _backfill_owner_block_site(eng) -> None:
  """Set each chat's owner-block site to its latest run that no longer runs.

  ``chats.owner_block_run_id`` used to move only when a turn end showed a new
  request; it is now the latest reply root that no longer grows, which every
  run moves when it stops running (owner_input_requests.block_site). A chat
  with such a run (finished or parked) gets its latest one; a chat without
  one keeps its value. A changed site bumps the projection
  clock, so a view holding the old site at the same version takes the new.
  Idempotent: a second pass finds every site already current.
  """
  from sqlalchemy import inspect as sa_inspect, text

  tables = set(sa_inspect(eng).get_table_names())
  if not {"chats", "chat_runs"} <= tables:
    return
  if "owner_block_run_id" not in {column["name"] for column in sa_inspect(eng).get_columns("chats")}:
    return
  with eng.begin() as conn:
    rows = conn.execute(text(
      "SELECT c.id, ("
      " SELECT r.id FROM chat_runs r WHERE r.chat_id = c.id"
      " AND r.status != 'running'"
      " ORDER BY r.started_at DESC, r.ended_at DESC, r.rowid DESC LIMIT 1"
      ") AS site FROM chats c"
    )).all()
    for chat_id, site in rows:
      if site is None:
        continue
      conn.execute(text(
        "UPDATE chats SET owner_block_run_id = :site,"
        " owner_requests_version = COALESCE(owner_requests_version, 0) + 1"
        " WHERE id = :id AND (owner_block_run_id IS NULL OR owner_block_run_id != :site)"
      ), {"site": site, "id": chat_id})


def _close_legacy_owner_cards(eng) -> dict[str, int]:
  """Close every saved legacy Restart card the removed settle paths could act on.

  Earlier releases asked for a restart with a transcript card (a ``question``
  block whose ``platform_action`` is ``{"type": "restart"}``), settled by its
  own press and written-reply paths. Restarts are owner requests now and no
  code creates such a card; this closes the ones still open so those paths
  can go. Old transcripts keep every card, read-only:

  - an unanswered card still offering Restart now (``awaiting_owner``) becomes
    ``expired``: nothing was restarted from it. Its unpressed wait that is
    still armed is withdrawn; one that already saw its ready boot is still
    owed to the agent and is left to its own delivery;
  - a pressed (``restart_requested``) or deferred (``deferred``) card whose
    wait no longer runs gets the outcome its wait reached (``activated`` or
    ``activation_uncertain``; ``expired`` for a deferred one), so it stops
    reading as in progress. While its wait still runs, the ready boot that
    settles the wait moves it, as before;
  - a chat whose ``pending_question_id`` names such a card is released.

  Key-request, vault and folder-delete cards and native questions carry no
  ``platform_action`` and are never touched. Cards are found through their
  activation waits (every card was saved with one) and the chats' pending
  questions, and only their assistant rows that carry a ``platform_action``
  are read. Runs after 0123 retired ``chats.messages``, so only message rows
  are rewritten. Idempotent: a closed card matches nothing. Plain SQL, never
  the ORM.
  """
  from sqlalchemy import inspect as sa_inspect, text

  counts = {"cards_closed": 0, "chats_released": 0, "waits_withdrawn": 0}
  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if not {"chats", "chat_waits", "chat_messages"} <= tables:
    return counts
  chat_columns = {c["name"] for c in inspector.get_columns("chats")}
  has_live = "chat_live_assistants" in tables
  has_version = "owner_requests_version" in chat_columns
  now = datetime.now(UTC).replace(tzinfo=None)

  def parsed(value):
    if isinstance(value, (bytes, str)):
      try:
        return json.loads(value)
      except ValueError:
        return None
    return value

  def restart_card(block) -> bool:
    action = block.get("platform_action") if isinstance(block, dict) else None
    return (block.get("type") == "question" and isinstance(action, dict)
            and action.get("type") == "restart")

  with eng.begin() as conn:
    candidates: dict[str, set[str]] = {}
    for chat_id, question_id in conn.execute(text(
      "SELECT chat_id, linked_question_id FROM chat_waits "
      "WHERE kind = 'platform_activation' AND linked_question_id IS NOT NULL"
    )):
      candidates.setdefault(chat_id, set()).add(question_id)
    pending = dict(conn.execute(text(
      "SELECT id, pending_question_id FROM chats WHERE pending_question_id IS NOT NULL"
    )).all())
    for chat_id, question_id in pending.items():
      candidates.setdefault(chat_id, set()).add(question_id)
    waits = {row["id"]: row for row in conn.execute(text(
      "SELECT id, chat_id, status, action_approved_at, resume_delivered_at, result_disposition "
      "FROM chat_waits WHERE kind = 'platform_activation'"
    )).mappings()}

    def close(block, chat_id: str) -> bool:
      """Settle one card in place; True when it changed."""
      action = block["platform_action"]
      status = action.get("status")
      wait = waits.get(action.get("wait_id"))
      if wait is not None and wait["chat_id"] != chat_id:
        wait = None
      running = (wait is not None and wait["resume_delivered_at"] is None
                 and wait["result_disposition"] is None and wait["status"] != "cancelled")
      if not block.get("answers") and status in (None, "awaiting_owner"):
        if running and wait["status"] == "armed" and wait["action_approved_at"] is None:
          conn.execute(text(
            "UPDATE chat_waits SET status = 'cancelled', cancelled_at = :now, "
            "result_disposition = 'withdrawn', result_disposed_at = :now "
            "WHERE id = :id AND result_disposition IS NULL AND resume_delivered_at IS NULL"
          ), {"now": now, "id": wait["id"]})
          waits[wait["id"]] = {**wait, "status": "cancelled", "result_disposition": "withdrawn"}
          counts["waits_withdrawn"] += 1
        action["status"] = "expired"
      elif status == "restart_requested" and not running:
        action["status"] = ("activated" if wait is not None and wait["status"] == "met"
                            else "activation_uncertain")
      elif status == "deferred" and not running:
        action["status"] = "expired"
      else:
        return False
      return True

    def close_in(blocks, chat_id: str, ids: set[str], found: set[str]) -> int:
      """Close the matching cards among ``blocks``; collect every card's id."""
      closed = 0
      for block in blocks if isinstance(blocks, list) else []:
        if isinstance(block, dict) and restart_card(block):
          found.add(block.get("question_id"))
          if block.get("question_id") in ids and close(block, chat_id):
            closed += 1
      return closed

    def assistant_blocks(message):
      if isinstance(message, dict) and message.get("role") == "assistant":
        return message.get("blocks")
      return None

    for chat_id, ids in candidates.items():
      found: set[str] = set()
      for seq, raw in conn.execute(text(
        "SELECT seq, body FROM chat_messages WHERE chat_id = :id AND role = 'assistant' "
        "AND body LIKE '%\"platform_action\"%' ORDER BY seq"
      ), {"id": chat_id}).all():
        message = parsed(raw)
        closed = close_in(assistant_blocks(message), chat_id, ids, found)
        if closed:
          conn.execute(text(
            "UPDATE chat_messages SET body = :body WHERE chat_id = :id AND seq = :seq"
          ), {"body": json.dumps(message), "id": chat_id, "seq": seq})
          counts["cards_closed"] += closed
      if has_live:
        snapshot = parsed(conn.execute(text(
          "SELECT snapshot FROM chat_live_assistants WHERE chat_id = :id"
        ), {"id": chat_id}).scalar())
        if isinstance(snapshot, dict) and close_in(snapshot.get("blocks"), chat_id, ids, set()):
          conn.execute(text("UPDATE chat_live_assistants SET snapshot = :snapshot WHERE chat_id = :id"),
                       {"snapshot": json.dumps(snapshot), "id": chat_id})
      if pending.get(chat_id) in found:
        conn.execute(text(
          "UPDATE chats SET pending_question_id = NULL"
          + (", owner_requests_version = COALESCE(owner_requests_version, 0) + 1" if has_version else "")
          + " WHERE id = :id AND pending_question_id = :qid"
        ), {"id": chat_id, "qid": pending[chat_id]})
        counts["chats_released"] += 1
  return counts


def _add_app_badge_kind(eng) -> None:
  """Say what an app's sidebar count means; every existing count is unread,
  which is all a badge could mean before."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "app_badge_state" not in inspector.get_table_names():
    return
  if "kind" not in {c["name"] for c in inspector.get_columns("app_badge_state")}:
    with eng.begin() as conn:
      conn.execute(text(
        "ALTER TABLE app_badge_state ADD COLUMN kind VARCHAR NOT NULL DEFAULT 'unread'"
      ))


def _add_app_runtime_models(eng) -> None:
  """Model rows an app adds to its accepted model provider while installed
  (app_runtime_models.py). Existing apps start with none. Idempotent."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "apps" not in set(inspector.get_table_names()):
    return
  if "runtime_models" in {c["name"] for c in inspector.get_columns("apps")}:
    return
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE apps ADD COLUMN runtime_models JSON"))


def _add_app_source_reviews(eng) -> None:
  """App source folders whose next build the owner reviews first
  (``app_source_review``). Every app source a project with members (now or
  before) works on starts out needing it: edits made there before this
  table were never noted. Idempotent."""
  from sqlalchemy import inspect as sa_inspect, text

  if not {"projects", "project_members"} <= set(sa_inspect(eng).get_table_names()):
    return
  data_dir = Path(os.environ.get("DATA_DIR", "/data")).resolve()
  apps_root = data_dir / "apps"
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS app_source_reviews ("
      "source_dir VARCHAR(512) NOT NULL PRIMARY KEY, changed_at DATETIME NOT NULL)"
    ))
    shared = conn.execute(text(
      "SELECT DISTINCT projects.root_path FROM projects "
      "JOIN project_members ON project_members.project_id = projects.id"
    )).scalars().all()
    now = datetime.now(UTC).replace(tzinfo=None)
    for stored in shared:
      root = Path(stored)
      root = (root if root.is_absolute() else data_dir / root).resolve()
      if root.parent == apps_root and not root.name.isdigit() and not root.name.startswith("."):
        conn.execute(text(
          "INSERT OR IGNORE INTO app_source_reviews (source_dir, changed_at) VALUES (:source, :at)"
        ), {"source": str(root), "at": now})


def _bound_remote_project_access(eng) -> None:
  """Access to a remote project is kept here for at most 31 days from when
  it is stored, whatever its host says (``remote_project_access``). Access
  stored before that may say longer, or never end: bound it once, from now,
  as if just stored. A model relay grant needs current access
  (``agent_relay.grant_current``), so a row the host stretched keeps one open
  no longer than any other, without a check that moves with the clock.
  Idempotent: a bounded row stays within a later bound."""
  from datetime import timedelta

  from sqlalchemy import inspect as sa_inspect, text

  if "received_project_invites" not in set(sa_inspect(eng).get_table_names()):
    return
  limit = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=31)
  with eng.begin() as conn:
    conn.execute(text(
      "UPDATE received_project_invites SET access_expires_at = :limit "
      "WHERE status = 'accepted' AND remote_project = :remote "
      "AND (access_expires_at IS NULL OR access_expires_at > :limit)"
    ), {"limit": limit, "remote": True})


def _bind_agent_relay_grants_to_invites(eng) -> None:
  """A model relay grant belongs to the accepted invitation whose membership
  registered it (``agent_relay``). Grants made before that was kept are bound
  to their project's latest accepted invitation, the membership a rejoin
  left current; a grant with none stays unbound, which keeps nothing open.
  Idempotent: only unbound grants are bound."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if not {"agent_relay_grants", "received_project_invites"} <= tables:
    return
  with eng.begin() as conn:
    if "invite_id" not in {c["name"] for c in inspector.get_columns("agent_relay_grants")}:
      conn.execute(text("ALTER TABLE agent_relay_grants ADD COLUMN invite_id VARCHAR(64)"))
    conn.execute(text(
      "UPDATE agent_relay_grants SET invite_id = ("
      "SELECT i.id FROM received_project_invites i "
      "WHERE i.status = 'accepted' AND i.remote_project = :remote "
      "AND i.from_host = agent_relay_grants.host "
      "AND i.remote_project_id = agent_relay_grants.remote_project_id "
      "ORDER BY i.responded_at DESC, i.id DESC LIMIT 1"
      ") WHERE invite_id IS NULL"
    ), {"remote": True})


def _retire_saved_copy_sessions(eng) -> None:
  """Never resume or fork provider history that may hold a saved copy's
  knowledge.

  Before this release a project saved from someone else's shared copy handed
  its AGENTS.md / CLAUDE.md and skills to every project chat as always-follow
  instructions, inside the turn text. They are now withheld until the owner
  reviews them (project_knowledge.from_outside), but a resumed session, or a
  branch forked from an earlier reply, keeps the earlier block in its own
  history. Each chat in such a project inherits no provider history on its
  next turn, by the same rule as session_links.forget_provider_history:
  every session its links, its run records and its current pointer name is
  retired (a session known only from a run or the pointer gets a link added
  already retired, since recording a link is best-effort), and an unstarted
  branch's deferred fork of another chat's session is dropped. The chat's
  next turn starts fresh, reseeded from its transcript. The files are not
  visible here, so a copy that shipped none is included too; that costs one
  fresh start. A chat taken out of a copy before this upgrade is covered
  when it is filed into one again
  (project_knowledge.forget_history_of_filed_chat). Helpers never received
  the block. Idempotent; chat history is untouched.
  """
  from sqlalchemy import inspect as sa_inspect, text
  tables = set(sa_inspect(eng).get_table_names())
  if not {"chat_session_links", "chats", "chat_runs", "projects"} <= tables:
    return
  copy_chats = """
    SELECT c.id FROM chats c JOIN projects p ON p.id = c.project_id
    WHERE json_type(p.template_snapshot_json, '$.source_copy') IS NOT NULL
  """
  sessions = f"""
    SELECT c.provider AS provider, c.session_id AS session_id, c.id AS chat_id
    FROM chats c WHERE c.session_id IS NOT NULL AND c.id IN ({copy_chats})
    UNION
    SELECT COALESCE(NULLIF(r.provider, ''), c.provider), r.provider_session_id, r.chat_id
    FROM chat_runs r JOIN chats c ON c.id = r.chat_id
    WHERE r.provider_session_id IS NOT NULL AND r.chat_id IN ({copy_chats})
  """
  now = datetime.now(UTC).replace(tzinfo=None)
  with eng.begin() as conn:
    conn.execute(text(f"""
      UPDATE chat_session_links SET resume_retired_at = :now
      WHERE resume_retired_at IS NULL AND (
        chat_id IN ({copy_chats})
        OR session_id IN (SELECT session_id FROM ({sessions}))
      )
    """), {"now": now})
    conn.execute(text(f"""
      INSERT INTO chat_session_links
        (provider, session_id, chat_id, first_seen_at, last_seen_at, resume_retired_at)
      SELECT s.provider, s.session_id, MIN(s.chat_id), :now, :now, :now FROM ({sessions}) s
      WHERE s.provider IS NOT NULL AND s.provider <> '' AND length(s.session_id) <= 128
        AND NOT EXISTS (
          SELECT 1 FROM chat_session_links l WHERE l.session_id = s.session_id
        )
      GROUP BY s.provider, s.session_id
    """), {"now": now})
    conn.execute(text(f"""
      UPDATE chats SET branch_origin = json_set(branch_origin, '$.fork', NULL)
      WHERE json_type(branch_origin, '$.fork') = 'object' AND id IN ({copy_chats})
    """))


def _record_credits_stable_installations(eng) -> None:
  """Record, once, the installations that predate installation-scoped credits keys.

  The stable release paid a local app's calls under its row number. A row
  number can be reused after purge, so it alone cannot say which installation
  paid. Only installations present at this upgrade are recorded; a fresh
  install records none, and nothing installed later is ever added.
  """
  from sqlalchemy import inspect as sa_inspect, text

  if "apps" not in sa_inspect(eng).get_table_names():
    return
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE IF NOT EXISTS credits_stable_installations ("
      "install_id VARCHAR(32) NOT NULL PRIMARY KEY, app_id INTEGER NOT NULL)"
    ))
    conn.execute(text(
      "INSERT OR IGNORE INTO credits_stable_installations (install_id, app_id) "
      "SELECT install_id, id FROM apps WHERE install_id IS NOT NULL"
    ))


def _retire_standing_pull_grants(eng) -> None:
  """Drop the retired Settings switch's standing pull-request grants.

  A guarded GitHub action now cites the owner's own chat message as its
  approval (owner_typed_messages.py), so the per-organization grant and its
  use log mean nothing. Dropped uses-first for the foreign key; idempotent.
  """
  from sqlalchemy import text
  with eng.begin() as conn:
    conn.execute(text("DROP TABLE IF EXISTS github_standing_pull_grant_uses"))
    conn.execute(text("DROP TABLE IF EXISTS github_standing_pull_grants"))


def _add_project_invite_kind(eng) -> None:
  """Record whether an invitation was sent to an @handle or is a link. One
  made before keeps no kind: a link's label could read like a handle."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "project_invites" not in inspector.get_table_names():
    return
  if "kind" not in {c["name"] for c in inspector.get_columns("project_invites")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE project_invites ADD COLUMN kind VARCHAR(16)"))


def _add_project_change_authors(eng) -> None:
  """A change typed together names everyone whose edits it holds. One recorded
  before stays credited to its actor alone (NULL)."""
  from sqlalchemy import inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  if "project_changes" not in inspector.get_table_names():
    return
  if "author_keys" not in {c["name"] for c in inspector.get_columns("project_changes")}:
    with eng.begin() as conn:
      conn.execute(text("ALTER TABLE project_changes ADD COLUMN author_keys JSON"))


def _add_chat_room_start(eng) -> None:
  """Save where a chat's agent began in its shared project's room, for chats
  that already ran in one. Idempotent.

  The room's folder in the chat's folder was made by the first run there, and
  a reply carries the id of its run. A chat for which that does not settle it
  stays empty, so all its messages count as unseen until its next turn: too
  many never tells the room's agent something it must not know."""
  from sqlalchemy import DateTime, bindparam, inspect as sa_inspect, text

  inspector = sa_inspect(eng)
  tables = set(inspector.get_table_names())
  if "chats" not in tables:
    return
  chat_folders = Path(os.environ.get("DATA_DIR", "/data")) / "chats"
  with eng.begin() as conn:
    if "room_start" not in {c["name"] for c in inspector.get_columns("chats")}:
      conn.execute(text("ALTER TABLE chats ADD COLUMN room_start JSON"))
    if not {"projects", "project_members", "chat_runs", "chat_messages"} <= tables:
      return
    chats = conn.execute(text(
      "SELECT c.id, c.project_id, MIN(m.joined_at) AS since FROM chats c "
      "JOIN projects p ON p.id = c.project_id JOIN project_members m ON m.project_id = p.id "
      "WHERE c.room_start IS NULL AND c.created_by_app_id IS NULL "
      "AND (p.trusted_at IS NULL OR m.revoked_at IS NULL OR m.revoked_at >= p.trusted_at) "
      "GROUP BY c.id, c.project_id"
    ).columns(since=DateTime)).all()
    for chat_id, project_id, since in chats:
      try:
        made = (chat_folders / chat_id / "agent-rooms").stat().st_mtime
      except OSError:
        continue
      entered = datetime.fromtimestamp(made, UTC).replace(tzinfo=None)
      # A room from before this share, or of another project the chat left
      # again (which takes the owner's trust), says nothing about this one.
      if entered < since or conn.execute(text(
        "SELECT 1 FROM projects WHERE id != :project AND trusted_at >= :entered"
      ).bindparams(bindparam("entered", entered, DateTime), project=project_id)).first():
        continue
      first_run = conn.execute(text(
        "SELECT id FROM chat_runs WHERE chat_id = :chat AND started_at <= :entered "
        "ORDER BY started_at DESC LIMIT 1"
      ).bindparams(bindparam("entered", entered, DateTime), chat=chat_id)).scalar()
      rows = conn.execute(text(
        "SELECT role, message_key FROM chat_messages WHERE chat_id = :chat ORDER BY seq"
      ), {"chat": chat_id}).all()
      reply = next((i for i, row in enumerate(rows) if row.message_key == json.dumps(first_run)), None)
      if reply is None:
        continue
      asked = reply > 0 and rows[reply - 1].role == "user"
      conn.execute(text("UPDATE chats SET room_start = :start WHERE id = :chat"), {
        "start": json.dumps({"access": f"{project_id}@{since.isoformat()}", "rows": reply - asked}),
        "chat": chat_id,
      })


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


_SCHEMA_MIGRATIONS = (
  # Full IDs are permanent identities, not sequence positions. Append new
  # work in execution order; never renumber a shipped ID to reconcile sources.
  ("0001_legacy_schema_convergence", _converge_legacy_schema),
  ("0002_chat_run_goal_objective", _add_chat_run_goal_objective),
  ("0003_chat_run_root_identity", _add_chat_run_root_identity),
  ("0004_app_identity_required", _require_app_identity),
  ("0005_connectors", _add_connectors_table),
  ("0006_connector_capability_identity", _add_connector_capability_identity),
  ("0007_chat_has_messages", _add_chat_has_messages),
  ("0008_chat_search_documents", _create_chat_search_tables),
  ("0009_app_connections_manage", _add_app_connections_manage),
  ("0010_chat_pending_question_id", _add_chat_pending_question_id),
  ("0011_delegation_parent_wake", _add_delegation_parent_wake),
  ("0012_connector_oauth_gcloud", _add_connector_oauth_gcloud_fields),
  ("0013_app_hosted_publication", _add_app_hosted_publication),
  ("0014_chat_run_goal_plan", _add_chat_run_goal_plan),
  ("0015_chat_run_goal_identity", _add_chat_run_goal_identity),
  ("0016_app_connect_manage", _add_app_connect_manage),
  ("0017_retire_restart_resume_toggle", _retire_restart_resume_toggle),
  ("0018_explicit_legacy_chat_models", _pin_established_legacy_chat_models),
  ("0019_chat_active_assistant_identity", _add_chat_active_assistant_identity),
  ("0020_app_project_templates", _add_app_project_templates),
  ("0021_project_chat_collection", _add_project_chat_collection),
  ("0022_project_artifacts", _add_project_artifacts),
  ("0023_project_color", _add_project_color),
  ("0024_chat_goal_dismissal", _add_chat_goal_dismissal),
  ("0025_attached_delegation_work", _add_attached_delegation_work),
  ("0026_chat_wait_condition_owner", _add_chat_wait_condition_owner),
  ("0027_chat_run_goal_identity_index", _repair_chat_run_goal_identity_index),
  ("0028_agent_coordination_rooms", _migrate_project_agent_messages),
  ("0029_agent_coordination_send_identity", _add_agent_coordination_send_identity),
  ("0030_agent_coordination_send_target", _add_agent_coordination_send_target),
  ("0031_chat_retention_orphan_repair", _repair_chat_retention_orphans),
  ("0032_owner_auth_mode", _add_owner_auth_mode),
  ("0033_shared_app_retention", _add_shared_app_retention),
  ("0034_shared_app_path_state", _migrate_shared_app_state_files),
  ("0035_project_artifact_drawer_state", _add_project_artifact_drawer_state),
  ("0036_chat_app_artifacts", _backfill_chat_app_artifacts),
  ("0037_explicit_active_chat_models", _pin_all_active_chat_models),
  ("0038_repair_active_chat_model_gaps", _repair_post_explicit_active_chat_models),
  ("0039_agent_work_claim_history", _make_agent_work_claim_history_durable),
  ("0040_provider_execution_admission", _add_provider_execution_admission),
  ("0041_app_runtime_revision", _add_app_runtime_revision),
  ("0042_linked_app_project_runtime", _link_app_project_runtime),
  ("0043_agent_coordination_delivery", _add_agent_coordination_delivery),
  ("0044_peer_context_delivery_cursor", _add_peer_context_delivery_cursor),
  ("0045_chat_live_assistants", _separate_chat_live_assistants),
  ("0046_chat_run_activity_delivery", _add_chat_run_activity_delivery),
  ("0047_chat_activity_positions", _add_chat_activity_positions),
  ("0048_delegation_result_incorporation", _add_delegation_result_incorporation),
  ("0048_typed_platform_activation_waits", _add_typed_platform_activation_waits),
  ("0049_autopilot_blocked_at", _add_autopilot_blocked_at),
  ("0050_chat_run_update_stream", _rename_chat_run_update_stream),
  ("0051_materialize_legacy_projects", _materialize_legacy_projects),
  ("0052_compatibility_cutover_data", _normalize_compatibility_cutover_data),
  ("0053_app_capability_contract_schema_6", _advance_app_capability_contract_schema_6),
  ("0054_retired_app_identities", _rename_retired_app_identities),
  ("0055_declarative_project_artifacts", _make_project_artifacts_declarative),
  ("0056_model_selection_ids", _migrate_model_selection_ids),
  ("0057_detach_retired_gauntlet_history", _detach_retired_gauntlet_history),
  ("0058_stable_app_package_identities", _add_stable_app_package_identities),
  ("0059_app_service_aliases", _add_app_service_aliases),
  ("0060_drop_platform_restart_executions", _drop_platform_restart_executions),
  ("0061_goal_plan_admission_revision", _add_goal_plan_admission_revision),
  # Retired: nothing maps chat_runs.progress_expires_at any more (turn
  # liveness is the runner's own process/stream state). The column stays
  # because the baked fallback platform can still map it.
  ("0062_chat_run_progress_lease", _add_chat_run_progress_lease),
  ("0063_durable_goal_records", _durable_goal_records),
  ("0063_chat_run_continuation_control", _add_chat_run_continuation_control),
  ("0064_require_git_app_sources", _require_git_app_sources),
  # Retired by 0066: nothing maps these tables or columns any more.
  ("0064_chat_continuity_journal", _add_chat_continuity_journal),
  ("0065_run_delivered_input_boundary", _add_run_delivered_input_boundary),
  ("0066_retire_chat_continuity_journal", _retire_chat_continuity_journal),
  ("0067_chat_drawer_covering_index", _add_chat_drawer_covering_index),
  ("0068_rename_inkling_to_evolve", _rename_inkling_to_evolve),
  ("0069_chat_pending_queue_index", _add_chat_pending_queue_index),
  ("0070_delegation_goal_task", _add_delegation_goal_task),
  ("0071_delegation_result_identity", _add_delegation_result_identity),
  ("0072_owner_timezone", _add_owner_timezone),
  ("0073_schedule_provenance", _record_schedule_provenance),
  ("0074_chat_owned_delegations", _allow_chat_owned_delegations),
  ("0075_notification_seen_at", _add_notification_seen_at),
  ("0076_legacy_helper_interruption", _add_legacy_helper_interruption),
  ("0077_chat_archive", _add_chat_archive),
  ("0077_note_recovery_attempted", _add_note_recovery_attempted),
  ("0078_browser_access_tables", _add_browser_access_tables),
  ("0079_chat_run_browser_lineage", _add_chat_run_browser_lineage),
  ("0080_embed_browser_lineage", _add_embed_browser_lineage),
  ("0078_agent_write_journal", _add_agent_write_journal),
  ("0081_browser_account_grants", _add_browser_account_grants),
  ("0081_goal_hold", _add_goal_hold),
  ("0082_run_owner_input_at", _add_run_owner_input_at),
  ("0082_drop_agent_write_journal", _drop_agent_write_journal),
  # Window-based, so it needs no journal. A new ID (not an edited 0082) so
  # databases that ran an earlier, journal-based draft also run this once.
  ("0083_retire_quiet_write_sessions", _retire_quiet_write_sessions),
  ("0084_chat_media_directory", _move_chat_media_out_of_generated),
  ("0085_app_shell_shortcuts", _add_app_shell_shortcuts),
  # Shipped to an instance under this id before 0084/0085 existed; renumbering
  # would rerun it there and swap the headings back.
  ("0083_swap_chat_note_sections", _swap_chat_note_sections),
  ("0086_drop_chat_note_backup", _drop_chat_note_backup),
  ("0087_transcript_rows", _add_transcript_rows),
  ("0088_chat_compaction_drafts", _add_chat_compaction_drafts),
  # Released to instances under this id; kept unique and appended after
  # main's ledger so it runs once wherever it has not run.
  ("0086_goal_execution_identity", _goal_execution_identity),
  ("0089_wait_result_receipts", _add_wait_result_receipts),
  ("0090_goal_dependencies", _add_goal_dependencies),
  ("0091_saved_decision_cards", _add_saved_decision_cards),
  ("0092_transfer_notice_revision", _add_transfer_notice_revision),
  ("0093_pending_goal_dependency_indexes", _index_pending_goal_dependencies),
  ("0094_retire_legacy_claim_notice_carriers", _retire_legacy_claim_notice_carriers),
  ("0095_unique_live_claim_follows", _enforce_unique_live_claim_follows),
  ("0096_app_accepted_consent", _add_app_accepted_consent),
  ("0097_core_contribution_review_runs", _allow_core_contribution_review_runs),
  ("0098_run_end_reason", _add_run_end_reason),
  ("0099_app_chat_scope_starts", _add_app_chat_scope_starts),
  ("0100_chat_branch_origin", _add_chat_branch_origin),
  ("0101_claim_revocation_outbox", _add_claim_revocation_outbox),
  ("0102_work_claim_text", _widen_work_claim_text),
  ("0103_shared_peer_note_bodies", _add_shared_peer_note_bodies),
  ("0104_claude_session_costs", _repair_claude_session_costs),
  ("0105_autopilot_push_mode", _add_autopilot_push_mode),
  ("0106_browser_grant_full_access", _add_browser_grant_full_access),
  ("0107_app_install_id", _add_app_install_ids),
  ("0108_chat_pending_revision", _add_chat_pending_revision),
  ("0109_channel_feeds", _add_channel_feeds),
  ("0110_schedule_state_out_of_app_data", _move_schedule_state_out_of_app_data),
  ("0111_project_trust_and_repository", _add_project_trust_and_repository),
  ("0112_project_change_base_revision", _add_project_change_base_revision),
  ("0113_live_copy_columns", _add_live_copy_columns),
  ("0114_autopilot_owner_choices", _add_autopilot_owner_choices),
  ("0115_owner_block_projection", _add_owner_block_projection),
  ("0116_chat_embed_member_grants", _let_project_members_embed_chats),
  ("0117_chat_agent_access", _add_chat_agent_access),
  ("0118_claim_work_report", _add_claim_work_report),
  ("0120_seed_historical_session_links", _seed_historical_session_links),
  ("0121_chat_unsnapshotted_prompt_index", _add_chat_unsnapshotted_prompt_index),
  ("0122_embed_delegation_lineage", _add_embed_delegation_lineage),
  ("0123_app_chat_list_covering_index", _add_app_chat_list_covering_index),
  ("0123_retire_transcript_mirror", _retire_transcript_mirror),
  ("0124_received_invite_remote_project", _add_received_invite_remote_project),
  ("0125_project_member_relay", _add_project_member_relay),
  ("0126_delegation_stop_boundary", _add_delegation_stop_boundary),
  ("0127_delegation_stop_resume", _add_delegation_stop_resume),
  ("0128_text_sessions", _add_text_sessions),
  ("0129_one_member_role", _one_member_role),
  ("0130_peer_note_project_audience", _add_peer_note_project_audience),
  ("0131_chat_run_end_index", _index_chat_run_end_time),
  ("0132_owner_input_muted_revision", _add_owner_input_muted_revision),
  ("0133_owner_block_site", _backfill_owner_block_site),
  ("0134_close_legacy_owner_cards", _close_legacy_owner_cards),
  # Main's 0122 is another migration: this index keeps its own ID (full IDs
  # are identities, not sequence positions) and is appended after main's
  # ledger, so it runs once wherever it has not.
  ("0122_chat_run_lifecycle_snapshot_index", _add_chat_run_lifecycle_snapshot_index),
  ("0135_app_badge_kind", _add_app_badge_kind),
  ("0136_app_runtime_models", _add_app_runtime_models),
  ("0138_app_source_reviews", _add_app_source_reviews),
  ("0137_bound_remote_project_access", _bound_remote_project_access),
  ("0140_bind_agent_relay_grants_to_invites", _bind_agent_relay_grants_to_invites),
  ("0139_retire_saved_copy_sessions", _retire_saved_copy_sessions),
  ("0141_credits_stable_installations", _record_credits_stable_installations),
  ("0142_retire_standing_pull_grants", _retire_standing_pull_grants),
  ("0142_project_invite_kind", _add_project_invite_kind),
  ("0143_project_change_authors", _add_project_change_authors),
  ("0144_chat_room_start", _add_chat_room_start),
  ("0145_goal_room_texts", _add_goal_room_texts),
  ("0146_chat_run_room", _add_chat_run_room),
  ("0147_notification_progress", _add_notification_progress),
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

  The first migration freezes the historical inspector-based convergence path.
  Existing installs run it once and record the outcome; fresh installs record
  the same baseline after ``create_all``. Future schema work appends a named
  function to ``_SCHEMA_MIGRATIONS`` instead of extending a boot-time scan.

  Each migration remains internally idempotent so a crash before its ledger
  insert safely retries it. The ledger row is committed only after the migration
  returns successfully.

  Before upgrading a pre-cutover local database or restoring its backup, run
  scripts/normalize-migration-ledger-20260908.py explicitly (see
  scripts/MIGRATION-CUTOVER.md). Startup does not infer historical equivalence.

  One runner owns the ledger: it reads the applied set once, executes pending
  entries in registry order, and records each success before continuing.
  """
  from sqlalchemy import inspect as sa_inspect

  if "apps" not in sa_inspect(eng).get_table_names():
    return
  _ensure_migration_ledger(eng)
  applied = _applied_migrations(eng)
  for version, migration in _SCHEMA_MIGRATIONS:
    if version in applied:
      continue
    migration(eng)
    _record_migration(eng, version)
    applied.add(version)
