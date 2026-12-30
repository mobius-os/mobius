# backend/app/routes/settings.py
"""Settings API: read/write owner-level configuration.

`routes/__init__.py` is frozen and only mounts the module's top-
level `router` symbol. We expose a single outer router with no
prefix that composes the three concerns (owner settings, model
registry, model-picker prefs) via `include_router`. Adding a new
owner-scoped surface = define a sub-router in this file and
`outer_router.include_router(...)` it below.
"""

import functools
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, StrictInt
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import models, provider_usage, providers
from app.config import get_settings as get_app_settings
from app.database import get_db
from app.deps import (
  Principal,
  get_current_owner,
  get_current_owner_for_lifecycle_control,
  get_current_owner_or_app,
  get_owner_app_or_chat_embed_for_models,
  get_owner_principal,
  reject_cross_site,
  require_account_owner,
)
from app.schemas import (
  ModelPrefsUpdate,
  ModelRegistryResponse,
  SettingsUpdate,
)

logger = logging.getLogger(__name__)

# Bound the version shell-out so a wedged CLI can never hang the
# settings request. `--version` is a near-instant probe; two seconds is
# generous headroom.
_VERSION_TIMEOUT = 2.0

# Release dates for the installed CLI versions, keyed by bare semver, so the
# Settings row can read "2.1.183 (2026-06-19)" instead of the raw CLI banner.
#
# Captured at image-build time by the Dockerfile (`npm view <pkg>@<v> time`,
# right after the global installs) into the JSON file below — keyed by the
# versions actually installed. A CLI pin bump therefore refreshes the date
# automatically, with no hand-maintained map to keep in lockstep and no test
# to satisfy. Read once and cached; every failure mode (the file absent on a
# dev checkout, or a build that couldn't reach the npm registry) degrades to
# an empty map, and the row then shows the bare version — never an error.
_CLI_RELEASE_DATES_PATH = "/app/cli-release-dates.json"


@functools.lru_cache(maxsize=1)
def _cli_release_dates() -> dict[str, str]:
  try:
    with open(_CLI_RELEASE_DATES_PATH) as f:
      data = json.load(f)
    if isinstance(data, dict):
      return {str(k): str(v) for k, v in data.items()}
  except (OSError, ValueError):
    pass
  return {}

# Bare semver inside a CLI's `--version` banner. Tolerant of both
# shapes the pinned CLIs print:
#   claude → "2.1.173 (Claude Code)"   → captures "2.1.173"
#   codex  → "codex-cli 0.134.0"       → captures "0.134.0"
# The trailing \S* keeps a pre-release/build suffix (e.g. "1.0.0-rc.1")
# attached to the version while still dropping the surrounding prose.
_SEMVER_RE = re.compile(r"\d+\.\d+\.\d+\S*")


def _format_cli_version(raw: str | None) -> str | None:
  """Normalize a CLI `--version` banner to "<version> (<date>)".

  Parses the bare semver out of the banner (dropping the codex-cli
  prefix and the "(Claude Code)" suffix), then appends the build-captured
  release date from `_cli_release_dates()`. Falls back to the bare
  version when the date is unknown, and passes None straight through
  (CLI absent / unresponsive) — the date lookup never blocks the row.
  """
  if raw is None:
    return None
  match = _SEMVER_RE.search(raw)
  # No recognizable semver (unexpected banner shape) → surface the raw
  # string rather than dropping the row entirely.
  if match is None:
    return raw
  version = match.group(0)
  date = _cli_release_dates().get(version)
  return f"{version} ({date})" if date else version


def _background_choice_payload(choice, *, include_enabled: bool = False) -> dict | None:
  if choice is None or choice.provider is None:
    return None
  out = {"provider": choice.provider, "model": None, "effort": None}
  if isinstance(choice.model, str) and choice.model.strip():
    out["model"] = choice.model.strip()
  if isinstance(choice.effort, str) and choice.effort.strip():
    out["effort"] = choice.effort.strip()
  if include_enabled:
    out["enabled"] = choice.enabled is not False
  return out


def _background_agents_payload(update) -> dict:
  rows = []
  seen = set()
  for choice in update.providers or []:
    row = _background_choice_payload(choice, include_enabled=True)
    if row is None or row["provider"] in seen:
      continue
    rows.append(row)
    seen.add(row["provider"])
  if not any(row.get("enabled") is not False for row in rows):
    raise HTTPException(
      status_code=422,
      detail="At least one background provider must be selected.",
    )
  return {"providers": rows}


def _keep_unselectable_background_rows(
  data_dir: str, stored, update: dict, existing: set[str],
) -> dict:
  """`update` with stored rows of `existing` providers that the save cannot
  have meant to change kept in their saved positions.

  That is each row of a provider that is not selectable now (a turned-off
  connection, or an app's while it is in the trash or awaiting approval) and
  each row the payload omits. Settings never sees the first kind
  (`background_agent_settings` hides them), so whatever it sent for such a
  provider is a placeholder that must not replace the owner's priority,
  model and effort. Settings always sends its whole draft and never removes
  a row, so an omitted row only means a draft built while the row was
  hidden, for example before an app came back from the trash.
  A provider that no longer exists drops out: app ids are reused after a hard
  delete, and a later app must not inherit the row.
  """
  rows = stored.get("providers") if isinstance(stored, dict) else None
  submitted = {row["provider"] for row in update["providers"]}
  kept = {
    index: row for index, row in enumerate(rows if isinstance(rows, list) else [])
    if isinstance(row, dict) and row.get("provider") in existing
    and (
      row["provider"] not in submitted
      or not providers.provider_selectable(data_dir, row["provider"])
    )
  }
  hidden = {row["provider"] for row in kept.values()}
  merged = [row for row in update["providers"] if row["provider"] not in hidden]
  for index in sorted(kept):
    merged.insert(min(index, len(merged)), kept[index])
  return {"providers": merged}


def _agent_settings_payload(agent_settings) -> dict:
  out: dict[str, object] = {}
  if agent_settings is None:
    return out
  fields_set = getattr(agent_settings, "model_fields_set", set())
  if "model" in fields_set:
    model = agent_settings.model
    out["model"] = model.strip() if isinstance(model, str) and model.strip() else None
  if "effort" in fields_set:
    effort = agent_settings.effort
    out["effort"] = effort.strip() if isinstance(effort, str) and effort.strip() else None
  if "effort_by_provider" in fields_set:
    raw = agent_settings.effort_by_provider
    if isinstance(raw, dict):
      out["effort_by_provider"] = {
        str(k): str(v) for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, str) and v.strip()
      }
    else:
      out["effort_by_provider"] = None
  return out


# Outer composer — this is what routes/__init__.py picks up. The
# real surfaces live on the three child surfaces below.
router = APIRouter()

# Owner-level settings.
settings_router = APIRouter(prefix="/api/settings", tags=["settings"])


# A CLI reports a different version only when its executable changes, so a
# probe's answer is kept for that exact executable: its PATH entry, resolved
# file, inode, size and mtime. An in-place upgrade replaces or rewrites that
# file (or moves the link), so the next read probes again. Failed probes are
# not kept. The lock lets concurrent Settings reads share one probe.
_cli_versions: dict[str, tuple[tuple, str]] = {}
_cli_versions_lock = threading.Lock()


def _cli_executable_identity(path: str) -> tuple | None:
  try:
    resolved = os.path.realpath(path)
    current = os.stat(resolved)
  except OSError:
    return None
  return (
    path, resolved, current.st_dev, current.st_ino, current.st_size,
    current.st_mtime_ns,
  )


def _cli_version(cmd: str) -> str | None:
  """Best-effort installed version of a CLI, or None if unavailable.

  Resolves the binary on PATH first so we never shell out blind, then
  reuses the version probed for that exact executable or probes it.
  """
  path = shutil.which(cmd)
  if path is None:
    return None
  identity = _cli_executable_identity(path)
  with _cli_versions_lock:
    known = _cli_versions.get(cmd)
    if identity is not None and known is not None and known[0] == identity:
      return known[1]
    version = _probe_cli_version(cmd)
    if version is not None and identity is not None:
      _cli_versions[cmd] = (identity, version)
    return version


def _probe_cli_version(cmd: str) -> str | None:
  """Run `<cmd> --version` under a short timeout. Every failure mode — a
  non-zero exit, a hang, or any OS error — degrades to None so the settings
  request can't break on a flaky CLI. Returns the trimmed first line of
  stdout (the CLIs print one line).
  """
  try:
    result = subprocess.run(
      [cmd, "--version"],
      capture_output=True,
      text=True,
      timeout=_VERSION_TIMEOUT,
    )
  except (subprocess.SubprocessError, OSError) as exc:
    logger.warning("%s --version failed: %s", cmd, exc)
    return None
  finally:
    # This synchronous route already runs on a worker, outside turn teardown.
    from app.file_cache import reclaim_provider_cache_sync
    reclaim_provider_cache_sync(cmd)
  if result.returncode != 0:
    return None
  first_line = result.stdout.strip().splitlines()
  return first_line[0].strip() if first_line else None


@settings_router.get("")
def get_settings_view(
  owner: models.Owner = Depends(get_current_owner),
) -> dict:
  """Returns which optional integrations are configured.

  `claude_version` / `codex_version` are probed once per installed
  executable (an in-place upgrade changes it and is probed again, see
  `_cli_version`), and are None when the CLI isn't installed or doesn't
  respond — the UI renders those read-only.
  """
  data_dir = get_app_settings().data_dir
  codex_creds = Path(data_dir) / "cli-auth" / "codex" / "auth.json"
  # The displayed current provider follows the last-selected model (the single
  # source of truth), so the picker never shows a provider that disagrees with
  # the model it would resolve.
  provider = providers.owner_default_provider(data_dir, owner.provider)
  agent_settings = providers.effective_agent_settings(
    data_dir, None, provider
  )
  return {
    "codex_authenticated": codex_creds.exists(),
    "provider": provider,
    "agent_settings": agent_settings,
    "background_agents": providers.background_agent_settings(
      data_dir, provider
    ),
    "helper_agents": providers.helper_agent_settings(data_dir),
    "skills_enabled": providers.skills_enabled(data_dir),
    "claude_compact_window": providers.claude_compact_window(data_dir),
    "claude_version": _format_cli_version(_cli_version("claude")),
    "codex_version": _format_cli_version(_cli_version("codex")),
    "provider_plans": provider_usage.configured_plan_labels(data_dir),
  }


@settings_router.get("/provider-usage/{provider_id}")
async def get_provider_usage(
  provider_id: str,
  refresh: bool = False,
  principal: Principal = Depends(get_owner_principal),
) -> dict:
  """Returns one connected provider's current plan allowance windows.

  `refresh` is the owner asking now: it skips the longer hold of an idle
  provider, never the short one that keeps many readers on one probe.

  Möbius's allowance is the owner's own account credit, so a shared-browser
  guest never reads it, as with the balance in providers/status."""
  if provider_id not in providers.PROVIDERS:
    raise HTTPException(status_code=404, detail="Unknown provider.")
  if provider_id == "mobius":
    require_account_owner(principal)
  data_dir = get_app_settings().data_dir
  if refresh:
    provider_usage.provider_usage_due(provider_id, data_dir)
  return await provider_usage.read_provider_usage(provider_id, data_dir)


class RedeemResetBody(BaseModel):
  # Spending a banked reset is immediate and irreversible, so the endpoint
  # refuses unless the caller sets this explicitly. A bare or accidental POST
  # (or an agent probing the route) is then a safe no-op, never a spent credit.
  confirm: bool = False
  credit_id: str | None = None
  expected_resets_left: StrictInt | None = None


class ClaudeExtraUsageBody(BaseModel):
  enabled: bool
  expected_enabled: bool
  confirm: bool = False


@settings_router.post(
  "/provider-usage/claude/extra-usage",
  dependencies=[Depends(reject_cross_site)],
)
async def set_claude_extra_usage(
  body: ClaudeExtraUsageBody,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
) -> dict:
  """Deliberately toggle an existing Claude extra-usage allowance."""
  if not body.confirm:
    raise HTTPException(status_code=400, detail="Confirmation is required.")
  data_dir = get_app_settings().data_dir
  current = await provider_usage.read_provider_usage(
    "claude", data_dir, force_refresh=True,
  )
  extra = current.get("extra_usage") if isinstance(current, dict) else None
  if not isinstance(extra, dict) or extra.get("manageable") is not True:
    raise HTTPException(
      status_code=409,
      detail="Set up usage credits in Claude before changing them here.",
    )
  if extra.get("enabled") is not body.expected_enabled:
    raise HTTPException(
      status_code=409,
      detail="Claude extra usage changed. Refresh Settings and try again.",
    )
  if body.enabled is body.expected_enabled:
    return current
  try:
    updated = await provider_usage.set_claude_extra_usage(
      data_dir,
      enabled=body.enabled,
    )
  except (OSError, RuntimeError, httpx.HTTPError) as exc:
    logger.warning("Claude extra usage update failed: %s", exc)
    raise HTTPException(
      status_code=502,
      detail="Claude could not change extra usage. Manage it on claude.ai.",
    ) from exc
  updated_extra = updated.get("extra_usage")
  if (
    not isinstance(updated_extra, dict)
    or updated_extra.get("enabled") is not body.enabled
  ):
    raise HTTPException(
      status_code=409,
      detail="Claude has not confirmed the extra-usage change yet.",
    )
  return updated


@settings_router.post(
  "/provider-usage/codex/redeem-reset",
  dependencies=[Depends(reject_cross_site)],
)
async def redeem_codex_reset(
  body: RedeemResetBody | None = None,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
) -> dict:
  """Redeem one banked Codex rate-limit reset. Immediate and irreversible."""
  if body is None or not body.confirm:
    raise HTTPException(
      status_code=400,
      detail="Redeeming a banked reset requires explicit confirmation.",
    )
  try:
    return await provider_usage.redeem_codex_reset(
      get_app_settings().data_dir,
      credit_id=body.credit_id if body else None,
    )
  except Exception as exc:  # noqa: BLE001 — surface a clean 502 to the UI
    logger.warning("codex reset redeem failed: %s", exc)
    raise HTTPException(
      status_code=502,
      detail="Couldn't reach Codex to redeem the reset. Try again shortly.",
    ) from exc


@settings_router.post(
  "/provider-usage/claude/redeem-reset",
  dependencies=[Depends(reject_cross_site)],
)
async def redeem_claude_reset(
  body: RedeemResetBody | None = None,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
) -> dict:
  """Redeem the exact Claude limit reset currently offered to this account."""
  if body is None or not body.confirm:
    raise HTTPException(
      status_code=400,
      detail="Redeeming a banked reset requires explicit confirmation.",
    )
  if not isinstance(body.credit_id, str) or not body.credit_id:
    raise HTTPException(status_code=409, detail="Claude did not offer a reset.")
  if body.expected_resets_left is None or body.expected_resets_left <= 0:
    raise HTTPException(
      status_code=409,
      detail="Claude's reset offer changed. Refresh Settings and try again.",
    )
  try:
    return await provider_usage.redeem_claude_reset(
      get_app_settings().data_dir,
      credit_id=body.credit_id,
      expected_resets_left=body.expected_resets_left,
    )
  except provider_usage.ClaudeResetOfferChanged as exc:
    raise HTTPException(
      status_code=409,
      detail="Claude's reset offer changed. Refresh Settings and try again.",
    ) from exc
  except (OSError, RuntimeError, httpx.HTTPError) as exc:
    logger.warning("Claude reset redeem failed: %s", exc)
    raise HTTPException(
      status_code=502,
      detail="Claude could not redeem the reset. Try again shortly.",
    ) from exc


@settings_router.post("", dependencies=[Depends(reject_cross_site)])
def update_settings(
  body: SettingsUpdate,
  owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
) -> dict:
  """Save owner-wide provider, model, skills, and background-agent settings.

  Delegated children retain the read surface but cannot rewrite the execution
  environment that owns their parent and future top-level runs.
  """
  if body.provider is not None:
    owner.provider = body.provider
  # `skills_enabled` lives in the shared agent-settings.json (the
  # Owner model is frozen / chmod 444), so it's persisted outside the
  # DB transaction. Merge into the existing file so we don't clobber
  # model/effort defaults the picker wrote there.
  sets_compact_window = "claude_compact_window" in body.model_fields_set
  if (
    body.skills_enabled is not None
    or sets_compact_window
    or body.background_agents is not None
    or body.helper_agents is not None
    or body.agent_settings is not None
  ):
    data_dir = get_app_settings().data_dir
    if body.background_agents is not None:
      providers.sync_app_model_providers(data_dir)
      existing_providers = set(providers.PROVIDERS) | {
        f"app-{app_id}" for (app_id,) in db.query(models.App.id)
      }

    def merge_settings(current: dict) -> dict:
      if body.skills_enabled is not None:
        current["skills_enabled"] = bool(body.skills_enabled)
      if sets_compact_window:
        current["claude_compact_window"] = body.claude_compact_window
      if body.agent_settings is not None:
        current.update(_agent_settings_payload(body.agent_settings))
        if body.provider in providers.PROVIDERS:
          # Legacy owner settings still submit provider + model together. Keep
          # that picker choice atomic for live model ids outside KNOWN_MODELS.
          current["provider"] = body.provider
        if "model" in body.agent_settings.model_fields_set:
          current.pop("model_installation", None)
          installation = providers.model_installation(current.get("provider"))
          if current.get("model") and installation:
            current["model_installation"] = installation
      if body.background_agents is not None:
        current["background_agents"] = _keep_unselectable_background_rows(
          data_dir,
          current.get("background_agents"),
          _background_agents_payload(body.background_agents),
          existing_providers,
        )
      if body.helper_agents is not None:
        rows = dict(current.get("helper_agents") or {})
        for provider, choice in body.helper_agents.items():
          rows[provider] = {
            **rows.get(provider, {}), **choice.model_dump(exclude_unset=True),
          }
        current["helper_agents"] = rows
      return current

    if not providers.update_agent_settings(data_dir, merge_settings):
      db.rollback()
      raise HTTPException(
        status_code=500,
        detail=(
          "Could not save agent settings: /data/shared/agent-settings.json "
          "could not be read or written. The previous settings are unchanged."
        ),
      )
  db.commit()
  return {"ok": True}


# ─── Model registry ─────────────────────────────────────────────────
#
# Mounted under the same router so the model surface stays adjacent
# to the rest of owner-level preferences. The picker only needs the
# combined list across providers; the upstream fetcher already does
# per-provider isolation (failure on one falls back to KNOWN_MODELS
# for that provider without affecting the other).

# Separate router instance — the model + prefs endpoints belong
# under different prefixes than /api/settings.
models_router = APIRouter(prefix="/api/models", tags=["models"])


@models_router.get("", response_model=ModelRegistryResponse)
async def list_model_registry(
  refresh: bool = Query(
    default=False,
    description="When true, bypass the 5-minute cache and re-fetch "
    "upstream. Used by the manage-models modal's explicit refresh.",
  ),
  _: models.Owner = Depends(get_owner_app_or_chat_embed_for_models),
) -> ModelRegistryResponse:
  """Returns the registry of available models per provider.

  Live data is cached for 5 minutes per provider. A fetch failure
  falls back to KNOWN_MODELS for that provider — the other
  provider's live data still flows.

  Accepts app-scoped tokens, unlike the rest of this module: the
  registry is read-only and model ids aren't secrets, and mini-apps
  with a model picker (e.g. a per-conversation model selector) need
  the list. General settings and preference writes stay owner-only;
  the model-picker preference projection is also read-only for apps.
  """
  data_dir = get_app_settings().data_dir
  registry = await providers.model_registry_snapshot(data_dir, force_refresh=refresh)
  if not registry.app_models_current:
    # Let the picker's bounded read retry run instead of caching stale rows.
    raise HTTPException(503, "The model list could not be refreshed. Please retry.")
  return ModelRegistryResponse(
    providers=registry.models, defaults=registry.defaults, replacements=registry.replacements,
  )


owner_router = APIRouter(prefix="/api/owner", tags=["owner"])


@owner_router.get("/model-prefs")
def get_model_prefs(
  owner: models.Owner = Depends(get_owner_app_or_chat_embed_for_models),
) -> dict:
  """Returns the owner's model-picker preferences.

  Owners without a saved preference receive the curated default hidden set.
  An explicitly saved `{"hidden_ids": []}` is distinct and shows every
  registry entry.
  """
  data_dir = get_app_settings().data_dir
  provider = providers.owner_default_provider(data_dir, owner.provider)
  settings = providers.effective_agent_settings(data_dir, None, provider)
  # Apps can seed a job picker without reading unrelated owner settings.
  selected = ({"provider": provider, "model": settings["model"],
               "effort": settings["effort"]} if settings.get("model") else None)
  # A New Chat shows this agent before its row exists, and a pick made there
  # writes the whole effort memory back, so it needs the saved one.
  for key in ("effort_by_provider", "model_installation"):
    if selected and settings.get(key):
      selected[key] = settings[key]
  return {
    "hidden_ids": providers.hidden_model_ids(owner.model_prefs_json),
    "recent_ids": providers.recent_model_ids(owner.model_prefs_json),
    "selected_agent": selected,
  }


@owner_router.patch("/model-prefs", dependencies=[Depends(reject_cross_site)])
def update_model_prefs(
  body: ModelPrefsUpdate,
  owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
) -> dict:
  """Applies per-model picker visibility changes and returns the full list.

  `hidden` maps a model id to whether it is hidden. Changes apply to the
  owner's effective list (the curated default set when nothing is saved), so
  a client never sends, and so can never clobber, models it did not touch.
  The result is always saved explicitly. Stale ids are tolerated: they sit in
  the prefs harmlessly.
  """
  # Two saves in flight (two Settings pages, the picker modal) must each apply
  # to the other's result. SQLite's BEGIN IMMEDIATE takes the write lock
  # before the read, so this read-modify-write cannot interleave; the commit
  # ends the request's previous implicit transaction first.
  db.commit()
  db.execute(text("BEGIN IMMEDIATE"))
  db.refresh(owner)
  hidden = list(providers.hidden_model_ids(owner.model_prefs_json))
  for model_id, hide in body.hidden.items():
    if hide and model_id not in hidden:
      hidden.append(model_id)
    elif not hide and model_id in hidden:
      hidden.remove(model_id)
  prefs = dict(owner.model_prefs_json or {})
  prefs["hidden_ids"] = hidden
  owner.model_prefs_json = prefs
  db.commit()
  return {
    "hidden_ids": hidden,
    "recent_ids": providers.recent_model_ids(prefs),
  }


@owner_router.get("/walkthrough")
def get_walkthrough(
  owner: models.Owner = Depends(get_current_owner),
) -> dict:
  """Reports whether the post-signup walkthrough should appear.

  The shell calls this once on mount and shows the WalkthroughOverlay
  iff `completed` is False. The timestamp is exposed so future
  analytics can read when the user got onboarded; the shell ignores
  it. Treats absence as "not completed yet" — fresh owners pre-
  migration land here with NULL and see the walkthrough exactly once.
  """
  completed_at = owner.walkthrough_completed_at
  return {
    "completed": completed_at is not None,
    "completed_at": completed_at.isoformat() if completed_at else None,
  }


@owner_router.post(
  "/walkthrough/complete",
  status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def mark_walkthrough_complete(
  owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
) -> Response:
  """Records walkthrough completion. Idempotent and write-once: a
  second POST is a no-op rather than refreshing the timestamp, so the
  original completion time stays accurate for downstream analytics
  (the model comment commits to that). We don't require a payload —
  completion is a single bit and there's nothing to configure."""
  if owner.walkthrough_completed_at is None:
    owner.walkthrough_completed_at = datetime.now(UTC)
    db.commit()
  return Response(status_code=204)


class OwnerTimezoneUpdate(BaseModel):
  timezone: str


@owner_router.get("/timezone")
def get_owner_timezone(
  owner: models.Owner = Depends(get_current_owner),
) -> dict:
  """Returns the owner's recorded IANA timezone, or null before any report."""
  return {"timezone": owner.timezone}


@owner_router.put("/timezone", dependencies=[Depends(reject_cross_site)])
async def set_owner_timezone(
  body: OwnerTimezoneUpdate,
  owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
) -> dict:
  """Records the owner's IANA timezone as reported by the shell's browser.

  Fixed wall-time schedules that are still the app's manifest default move to
  this zone now; schedules the owner chose keep their own zone.
  """
  from app import cron_tz, install

  zone = body.timezone.strip()
  if not cron_tz.valid_timezone(zone):
    raise HTTPException(400, f"Unknown IANA timezone: {zone!r}")
  if owner.timezone != zone:
    owner.timezone = zone
    db.commit()
  await install.converge_manifest_schedule_zones(db, zone)
  return {"timezone": zone}


# Compose: a single outer router so routes/__init__.py's frozen
# `_load("settings")` picks up all the surfaces.
router.include_router(settings_router)
router.include_router(models_router)
router.include_router(owner_router)


@router.get("/api/setup")
def dependency_setup_status(_: models.Owner = Depends(get_current_owner)):
  from app import app_setup
  return app_setup.status()


@router.post("/api/setup/rerun", status_code=202, dependencies=[Depends(reject_cross_site)])
async def rerun_dependency_setup(_: models.Owner = Depends(get_current_owner_for_lifecycle_control)):
  from app import app_setup
  app_setup.request_run(cancel=True)
  return {"status": "pending"}
