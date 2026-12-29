"""Two-phase startup for the owner-facing service.

Process setup and database verification run first. Database-backed ownership,
reconciliation, and background work run only after migrations complete and the
live database has every mapped table and column. An incompatible database can
therefore serve bounded diagnostics without executing partial maintenance.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import inspect
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Awaitable, Callable, Protocol

from app.boot_timing import BootStopwatch
from app.database import SessionLocal
from app.memory_observability import record_memory_checkpoint
from app.storage_io import atomic_write

if TYPE_CHECKING:
  from app.bootstrap import BootstrapOutcome


class StartupState(Protocol):
  reconciliation_failed: bool


class StartupApp(Protocol):
  state: StartupState


class StartupSettings(Protocol):
  data_dir: str


@dataclass(frozen=True)
class DatabaseBootResult:
  """One explicit verdict for every database-backed startup owner."""

  schema_gaps: tuple[str, ...] = ()
  failure_reason: str | None = None
  # What the owner is told about the failure, where the reason alone is not
  # enough to act on.
  detail: str | None = None

  @property
  def reason(self) -> str | None:
    if self.failure_reason:
      return self.failure_reason
    if self.schema_gaps:
      return "schema_mismatch"
    return None

  @property
  def serviceable(self) -> bool:
    return self.reason is None


@dataclass(frozen=True)
class PlatformSkillsRun:
  """A skills reconcile subprocess that boot has started and not yet joined."""

  process: subprocess.Popen
  output: IO[str]
  started: float


@dataclass
class StartupContext:
  app: StartupApp
  settings: StartupSettings
  boot_id: str
  init_db: Callable[[], DatabaseBootResult]
  install_pm_commit_launcher: Callable[[Path, Path], bool]
  assert_provider_defaults: Callable[[object], None]
  logger: logging.Logger = field(
    default_factory=lambda: logging.getLogger(__name__)
  )
  restart_authorization: str | None = None
  manual_reconciled_chats: list[str] = field(default_factory=list)
  restart_fallback_chats: list[str] = field(default_factory=list)
  database_boot: DatabaseBootResult = field(default_factory=DatabaseBootResult)
  # Names of best-effort startup tasks that raised and were swallowed. A
  # non-behavioral seam (the plan still fails open) that makes a silently
  # skipped task — e.g. a database-phase task that ImportErrors because a merge
  # dropped a chat_writer command it lazily imports (the 2026 assistant-backfill
  # regression) — assertable by a contract test and visible to diagnostics,
  # instead of vanishing into a single ERROR log line.
  failed_tasks: list[str] = field(default_factory=list)
  # Default apps that failed only transiently, retried once serving.
  bootstrap_retry: BootstrapOutcome | None = None
  # The platform-skills reconcile started at the top of boot and not yet
  # joined (see _start_platform_skills_reconcile).
  platform_skills: PlatformSkillsRun | None = None
  # Times every task below and the lifespan phases around them (boot_timing).
  stopwatch: BootStopwatch = field(default_factory=BootStopwatch)


TaskAction = Callable[[StartupContext], object | Awaitable[object]]


@dataclass(frozen=True)
class StartupTask:
  name: str
  action: TaskAction
  checkpoint: str | None = None
  # Most startup repair is best-effort so a narrow optional failure does not
  # hide the owner's recovery surface. A task that gates execution safety may
  # instead fail the database boot closed with one explicit diagnostic reason.
  database_failure_reason: str | None = None


# Readiness waits for the whole plan, so a task this slow visibly delays every
# restart; naming it in the log is what makes such a regression noticeable.
SLOW_STARTUP_TASK_SECONDS = 0.5


async def run_startup_tasks(
  context: StartupContext,
  tasks: tuple[StartupTask, ...],
) -> None:
  """Run the fixed boot plan in order with explicit failure semantics."""
  for task in tasks:
    try:
      result = task.action(context)
      if inspect.isawaitable(result):
        await result
    except Exception as exc:
      context.failed_tasks.append(task.name)
      context.logger.error(
        "startup task %s failed: %s",
        task.name,
        exc,
        exc_info=True,
      )
      if task.database_failure_reason:
        context.database_boot = DatabaseBootResult(
          failure_reason=task.database_failure_reason,
        )
        break
    else:
      if task.checkpoint:
        record_memory_checkpoint(task.checkpoint)
    finally:
      # The boot stopwatch is the one clock: it records the step and hands back
      # how long it took, which is what decides whether the task is named here.
      elapsed = context.stopwatch.lap(task.name)
      if elapsed >= SLOW_STARTUP_TASK_SECONDS:
        context.logger.info(
          "startup task %s took %.1fs", task.name, elapsed,
        )


async def run_startup_plan(context: StartupContext) -> DatabaseBootResult:
  """Run process setup, then database services only when schema-safe.

  Returns the database verdict used by HTTP diagnostics and long-lived
  supervisors, keeping one serviceability decision for the entire boot.
  """
  try:
    return await _run_startup_plan(context)
  finally:
    # A plan cut short before the join task must still reap and report the
    # reconcile process it started; a no-op once the plan joined it.
    if context.platform_skills is not None:
      await run_startup_tasks(context, (_JOIN_PLATFORM_SKILLS,))


async def _run_startup_plan(context: StartupContext) -> DatabaseBootResult:
  await run_startup_tasks(context, PROCESS_STARTUP_TASKS)
  if not context.database_boot.serviceable:
    detail = (
      ", ".join(context.database_boot.schema_gaps)
      or str(context.database_boot.failure_reason)
    )
    context.logger.critical(
      "database startup degraded (%s); skipped %d database task(s): %s",
      context.database_boot.reason,
      len(DATABASE_STARTUP_TASKS),
      detail,
    )
    record_memory_checkpoint("startup_database_degraded")
    return context.database_boot
  await run_startup_tasks(context, DATABASE_STARTUP_TASKS)
  if not context.database_boot.serviceable:
    context.logger.critical(
      "database startup degraded (%s); required startup task did not settle",
      context.database_boot.reason,
    )
    record_memory_checkpoint("startup_database_degraded")
    return context.database_boot
  if context.failed_tasks:
    # Fail-open kept the server serviceable, but a swallowed database-phase task
    # (e.g. an ImportError from a dropped chat_writer command) means a reconcile
    # or backfill silently did not run. Surface it prominently so it is not lost
    # in a single per-task ERROR line — the assistant-backfill regression class.
    context.logger.error(
      "startup completed with %d swallowed task failure(s): %s",
      len(context.failed_tasks),
      ", ".join(context.failed_tasks),
    )
  return context.database_boot


def _refresh_commit_launcher(context: StartupContext) -> None:
  context.install_pm_commit_launcher(
    Path(__file__).resolve().parents[1] / "scripts" / "pm-commit",
    Path(context.settings.data_dir) / ".pm-commit",
  )


def _validate_provider_defaults(context: StartupContext) -> None:
  from app.providers import PROVIDER_NAMES

  context.assert_provider_defaults(PROVIDER_NAMES)


_DOCKERFILE = Path(__file__).resolve().parents[2] / "Dockerfile"


def _check_codex_sdk_pin(_context: StartupContext) -> None:
  """Name an image whose Codex SDK differs from the served source's pin.

  Served source can move ahead of the image (an update that needs a rebuild).
  This logs the mismatch at boot in addition to, not instead of, whatever the
  first Codex turn then raises. It reads package metadata only: importing the
  SDK here would load it on every boot (#1623 keeps it lazy). The import
  contract itself is checked by test_codex_sdk_contract and the image build.
  """
  try:
    dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
  except FileNotFoundError:
    return  # The baked fallback platform carries no Dockerfile.
  match = re.search(r"(?m)^ARG CODEX_SDK_VERSION=(\S+)$", dockerfile)
  if not match:
    raise RuntimeError("Dockerfile does not pin CODEX_SDK_VERSION")
  try:
    installed = importlib.metadata.version("openai-codex")
  except importlib.metadata.PackageNotFoundError:
    installed = "not installed"
  if installed != match.group(1):
    raise RuntimeError(
      f"openai-codex is {installed} but the Dockerfile pins {match.group(1)}; "
      "Codex chats may fail until the image is rebuilt"
    )


def _check_agent_settings_readable(context: StartupContext) -> None:
  """Do not run on owner settings that exist but cannot be read.

  Their readers treat such a file as empty, which would turn providers the
  owner switched off back on and send background work to the default one.
  """
  path = Path(context.settings.data_dir) / "shared" / "agent-settings.json"
  try:
    path.read_bytes()
  except FileNotFoundError:
    pass


def _sweep_codex_provider_sessions(context: StartupContext) -> None:
  """Reclaim Codex working state before any optional config write or SQLite."""
  from app.provider_session_retention import sweep_stale_provider_sessions

  codex = sweep_stale_provider_sessions(context.settings.data_dir)
  if codex["status"] == "skipped_active":
    context.logger.info("provider session retention skipped while Codex is active")
    return
  if codex["reclaimed_bytes"]:
    context.logger.info(
      "provider session retention reclaimed %d bytes from %d Codex files",
      codex["reclaimed_bytes"], codex["removed_files"],
    )
  stores = codex.get("stores") or {}
  if codex.get("store_reclaimed_bytes") or not stores.get("complete", True):
    context.logger.info(
      "Codex store compaction reclaimed %d bytes (complete=%s)",
      codex.get("store_reclaimed_bytes", 0), stores.get("complete"),
    )
  if codex["errors"]:
    context.logger.warning(
      "provider session retention skipped %d Codex file(s)", codex["errors"],
    )


def _configure_claude_settings_defaults(context: StartupContext) -> None:
  """Seed Möbius's Claude settings defaults without blocking reclaim."""
  from app.provider_session_retention import ensure_claude_settings_defaults

  added = ensure_claude_settings_defaults(context.settings.data_dir)
  if added:
    context.logger.info("set Claude settings defaults: %s", ", ".join(added))


def _remove_legacy_app_engine_homes(context: StartupContext) -> None:
  """Drop app model engine homes older versions kept in app storage."""
  from app import models
  from app.providers import remove_legacy_app_engine_homes

  with SessionLocal() as db:
    app_ids = [
      app_id for app_id, contract in db.query(models.App.id, models.App.capability_contract)
      if isinstance(contract, dict) and isinstance(contract.get("model_provider"), dict)
    ]
  removed = remove_legacy_app_engine_homes(context.settings.data_dir, app_ids)
  if removed:
    context.logger.info("removed legacy app engine homes: %s", ", ".join(removed))


def _import_subagents_app_choices(context: StartupContext) -> None:
  """Move the retired Subagents app's saved helper choices into Settings."""
  import json

  from app import models
  from app.providers import import_subagents_app_choices

  with SessionLocal() as db:
    row = db.query(models.App.id).filter(
      models.App.slug == "subagents", models.App.deleted_at.is_(None),
    ).first()
  if row is None:
    return
  saved = Path(context.settings.data_dir) / "apps" / str(row.id) / "config.json"
  try:
    config = json.loads(saved.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return
  if import_subagents_app_choices(context.settings.data_dir, config):
    context.logger.info("helper choices moved from the Subagents app into Settings")


def _migrate_saved_theme(context: StartupContext) -> None:
  """Bring a saved theme.css forward before the theme is served.

  Two fix-forward steps, each idempotent and missing-file-safe, and each the
  only code that knows its old values: the legacy --surface2 token becomes
  --surface-2 (no alias, so the owner's value would otherwise be lost), and
  retired default colours saved by a light/dark switch (the page palette, the
  dark text colour) move to the current ones (owner-chosen colours are left
  alone). Runs before the database
  phase because it only touches shared/theme.css.
  """
  from app.theme import migrate_retired_default_palette, migrate_theme_surface2_token

  data_dir = context.settings.data_dir
  if migrate_theme_surface2_token(data_dir):
    context.logger.info("migrated saved theme.css --surface2 -> --surface-2")
  if migrate_retired_default_palette(data_dir):
    context.logger.info("moved saved theme.css from retired default colours")


_SKILL_RECONCILER = Path(__file__).resolve().parents[1] / "scripts" / "init_skills.py"


_SKILL_RECONCILE_TIMEOUT_SECONDS = 120


def _start_platform_skills_reconcile(context: StartupContext) -> None:
  """Start applying the checkout's skill templates, without waiting for it.

  Templates follow the served source, so a release that only changes them
  needs a restart rather than a new container image. Local edits stay put and
  are marked for review by the reconciler itself.

  The reconciler is a separate process that touches only /data/shared/skills,
  its sidecars and the checkout's read-only Git history, never the database,
  so it overlaps the remaining process setup and the database tasks before
  "complete platform update swap". "reconcile platform skills" joins it
  before anything else that may touch those files: the swap rewrites the
  checkout it reads, and app installs (bootstrap apps, app update batches)
  run the same reconcile under an in-process lock this process cannot hold.
  """
  from app.config import _read_build_info

  if "backend/scripts/init_skills.py" in (_read_build_info().get("image_inputs") or {}):
    # An image built before this handoff still runs its own reconciler from
    # the entrypoint with its baked seeds. Running both would let the older
    # one retire and revert templates this checkout adds on every restart, so
    # the served step takes over only once the container is replaced.
    context.logger.info("platform skills stay with this image until it is replaced")
    return
  # A file, not a pipe: nothing reads the output until the join.
  output = tempfile.TemporaryFile("w+", encoding="utf-8")
  context.platform_skills = PlatformSkillsRun(
    process=subprocess.Popen(
      [sys.executable, str(_SKILL_RECONCILER)],
      stdout=output, stderr=subprocess.STDOUT,
    ),
    output=output,
    started=time.monotonic(),
  )


async def _reconcile_platform_skills(context: StartupContext) -> None:
  """Wait for the skills reconcile started at the top of boot and report it."""
  run, context.platform_skills = context.platform_skills, None
  if run is None:
    return
  remaining = _SKILL_RECONCILE_TIMEOUT_SECONDS - (time.monotonic() - run.started)
  try:
    await asyncio.to_thread(run.process.wait, timeout=max(0.0, remaining))
  except subprocess.TimeoutExpired:
    run.process.kill()
    run.process.wait()
    raise
  finally:
    run.output.seek(0)
    for line in run.output.read().splitlines():
      if line.strip():
        context.logger.info("%s", line)
    run.output.close()
  if run.process.returncode != 0:
    raise RuntimeError(f"skill reconciler exited {run.process.returncode}")


def _initialize_database(context: StartupContext) -> None:
  try:
    context.database_boot = context.init_db()
  except Exception as exc:
    context.logger.critical(
      "database initialization failed: %s", exc, exc_info=True,
    )
    context.database_boot = DatabaseBootResult(
      failure_reason="database_initialization_failed",
    )
  record_memory_checkpoint("startup_database_checked")


def _verify_app_identity_cutover(context: StartupContext) -> None:
  from app.database import engine
  from app.schema_migrations import app_identity_cutover_is_current

  if not app_identity_cutover_is_current(engine, context.settings.data_dir):
    raise RuntimeError("app identity database/filesystem cutover is incomplete")


async def _recover_text_sessions(context: StartupContext) -> None:
  """Accepted co-editing changes that a crash kept from the file are written
  now (``text_sessions``)."""
  from app import text_sessions

  recovered = await text_sessions.recover_unsaved()
  if recovered:
    context.logger.info("recovered %s co-editing sessions", recovered)


def _settle_launcher_sessions(context: StartupContext) -> None:
  from app import launcher_side
  from app.database import SessionLocal

  with SessionLocal() as db:
    launcher_side.settle_sessions(db, Path(context.settings.data_dir))


def _refresh_service_token(context: StartupContext) -> None:
  from app import auth, models

  with SessionLocal() as db:
    owner = db.query(models.Owner).first()
    if owner and auth.refresh_service_token(owner.username, owner.token_epoch):
      context.logger.info("service token refreshed")


def _purge_expired_chats(context: StartupContext) -> None:
  from app.chat_retention import purge_expired_chat_tombstones

  from app.agent_coordination import delete_unreferenced_bodies

  with SessionLocal() as db:
    purged = purge_expired_chat_tombstones(db)
    if not purged:
      # A purge already swept; otherwise converge any shared peer-note body
      # that concurrent prunes left behind.
      delete_unreferenced_bodies(db)
      db.commit()
  if purged:
    context.logger.info("purged %s expired chat tombstone(s)", len(purged))


def _backfill_prompt_snapshots(context: StartupContext) -> None:
  from app.chat import _chat_settings_dict, _custom_system_prompt, _read_skill_text
  from app.system_prompts import backfill_started_chat_prompt_snapshots

  with SessionLocal() as db:
    count = backfill_started_chat_prompt_snapshots(
      db,
      lambda chat: (
        _custom_system_prompt(_chat_settings_dict(chat))
        or _read_skill_text()
      ),
    )
    db.commit()
  if count:
    context.logger.info(
      "captured system prompt snapshots for %s existing chats",
      count,
    )


def _read_restart_authorization(context: StartupContext) -> None:
  from app.restart_ledger import authorized_restart_nonce

  context.restart_authorization = authorized_restart_nonce()


def _freeze_legacy_app_runtimes(context: StartupContext) -> None:
  """Freeze pre-isolation live files before any editing or scheduled work resumes."""
  from app.applied_app_runtime import (
    adopt_accepted_creations,
    bootstrap_legacy_runtimes,
    migrate_accepted_service_contracts,
    migrate_legacy_job_declarations,
    prune_runtime,
  )
  from app import app_python_env, models
  # No Apply can run yet, so every staged env build is an interrupted one.
  app_python_env.discard_interrupted_builds(context.settings.data_dir)
  with SessionLocal() as db:
    count, warnings = bootstrap_legacy_runtimes(db)
    service_count, service_warnings = migrate_accepted_service_contracts(db)
    job_count, job_warnings = migrate_legacy_job_declarations(db)
    warnings.extend(service_warnings)
    warnings.extend(adopt_accepted_creations(db)[1])
    warnings.extend(job_warnings)
    for app in db.query(models.App).all():
      try:
        prune_runtime(app)
      except (OSError, RuntimeError) as exc:
        warnings.append(f"app {app.id} runtime cleanup: {exc}")
  if count:
    context.logger.info("froze %d deployed app runtime baseline(s)", count)
  if job_count:
    context.logger.info(
      "migrated %d legacy app job execution declaration(s)", job_count,
    )
  if service_count:
    context.logger.info(
      "migrated %d accepted app service declaration(s)", service_count,
    )
  for warning in warnings:
    context.logger.warning("app runtime migration: %s", warning)


async def _complete_platform_swap(context: StartupContext) -> None:
  """Finish what boot left of an update swap before chats resume.

  Boot normally merged the late edits back before this process imported
  anything. A conflict is parked on a frozen copy and handed to one resolver
  chat; resumes wait until it is done.
  """
  import asyncio

  from app import platform_update

  try:
    outcome = await asyncio.to_thread(platform_update.complete_platform_swap)
  except platform_update.BootTransactionError:
    raise  # This task's failure reason: never resume on an unplaced checkout.
  except Exception:
    # Anything else stays best effort, as before: the swap record stays, so
    # every turn is told its late edits may not be loaded yet.
    context.logger.exception("platform update swap could not be finished")
    return
  if outcome:
    context.logger.info("platform update swap: %s", outcome)
  if outcome == "conflict":
    with SessionLocal() as db:
      await platform_update.create_platform_conflict_resolver_chat(db)


async def _check_app_parts(context: StartupContext) -> None:
  """Hand an agent the apps whose parts of Möbius this version changed."""
  from app import app_part_checks

  await app_part_checks.check()


def _confirm_platform_swap_loaded(context: StartupContext) -> None:
  """Confirm an update this started server settles by itself, or start the
  bounded check that waits for its container replacement's confirmation."""
  from app import deployment_control, platform_update

  if platform_update.confirm_platform_swap_loaded():
    context.logger.info("platform update swap: confirmed loaded")
    return
  record = platform_update.read_prepared_update()
  if record and record["operation"]:
    deployment_control.schedule_settle_image_update_after_boot()


def _reconcile_startup_chats(context: StartupContext) -> None:
  from app.chat import reconcile_startup_chats

  try:
    with SessionLocal() as db:
      result = reconcile_startup_chats(
        db,
        restart_authorization=context.restart_authorization,
      )
    context.manual_reconciled_chats = result.manual
    context.restart_fallback_chats = result.restart_parks
  except Exception:
    context.app.state.reconciliation_failed = True
    raise


async def _interrupt_legacy_read_helpers(context: StartupContext) -> None:
  """Settle old read-only work before chat and helper recovery can run."""
  from app.delegations import interrupt_legacy_read_helpers
  from app.chat_writer import ResolvePark, await_ack, get_writer

  with SessionLocal() as db:
    count, parks = interrupt_legacy_read_helpers(db)
  for chat_id, run_token in parks:
    await await_ack(get_writer().submit(ResolvePark(
      chat_id=chat_id, run_token=run_token,
    )))
  if count:
    context.logger.info("interrupted %d legacy read helper(s)", count)


def _reconcile_agent_lifecycle(context: StartupContext) -> None:
  from app.agent_lifecycle import reconcile_run_updates

  with SessionLocal() as db:
    repaired = reconcile_run_updates(db)
  if repaired:
    context.logger.info(
      "repaired %d stale agent lifecycle run projection(s)", repaired,
    )


def _reap_staging_bundles(_context: StartupContext) -> None:
  from app.compiler import reap_staging_bundles

  reap_staging_bundles()


def _sweep_git_transfers(_context: StartupContext) -> None:
  """Discard Git transfers an earlier process left unfinished."""
  from app.git_transfers import git_transfer_root

  shutil.rmtree(git_transfer_root(), ignore_errors=True)


def _sweep_contribution_git_scratch(_context: StartupContext) -> None:
  """Discard contribution Git scratch an earlier process left behind."""
  from app.github_contribution_git import sweep_scratch_root

  sweep_scratch_root()


async def _revoke_orphaned_project_publications(context: StartupContext) -> None:
  from app.routes.app_publication import revoke_orphaned_project_publications

  with SessionLocal() as db:
    revoked = await revoke_orphaned_project_publications(context.settings, db)
  if revoked:
    context.logger.warning(
      "revoked %d public link(s) whose project folder was gone", revoked,
    )


async def _reconcile_compiled_bundles(context: StartupContext) -> None:
  from app.compiler import (
    reap_orphaned_bundles,
    reconcile_missing_bundles,
    reconcile_outdated_bundles,
  )

  with SessionLocal() as db:
    healed = await reconcile_missing_bundles(db)
    migrated = await reconcile_outdated_bundles(db)
    removed = reap_orphaned_bundles(db)
  if healed or migrated or removed:
    context.logger.info(
      "compiled-bundle reconciliation: healed=%d migrated=%d reaped=%d",
      len(healed),
      len(migrated),
      len(removed),
    )


def _retire_integrated_provenance(context: StartupContext) -> None:
  from app.app_apply import retire_integrated_app_provenance

  with SessionLocal() as db:
    retired, warnings = retire_integrated_app_provenance(db)
  if retired or warnings:
    context.logger.info(
      "app provenance retirement: retired=%d warnings=%d",
      retired,
      len(warnings),
    )
  for warning in warnings:
    context.logger.warning("app provenance retirement: %s", warning)


def _start_chat_writer(_context: StartupContext) -> None:
  from app.chat_writer import start_writer

  start_writer()


def _backfill_active_assistant_identities(context: StartupContext) -> None:
  """Route the legacy parked-question identity repair through chat_writer."""
  from app import models
  from app.chat_writer import (
    BackfillAssistantIdentity,
    get_writer,
    wait_ack,
  )

  with SessionLocal() as db:
    candidate_ids = [
      row[0] for row in (
        db.query(models.Chat.id)
        .filter(
          models.Chat.deleted_at.is_(None),
          models.Chat.active_assistant_message_id.is_(None),
          # The schema migration already backfills ordinary live snapshots.
          # Only id-less parked-question rows need a transcript rewrite, so
          # keep boot work proportional to that narrow legacy population.
          models.Chat.pending_question_id.isnot(None),
        )
        .all()
      )
    ]
  changed = 0
  for chat_id in candidate_ids:
    changed += int(wait_ack(get_writer().submit(
      BackfillAssistantIdentity(chat_id=chat_id),
    )) or 0)
  if changed:
    context.logger.info(
      "backfilled active assistant identity for %d legacy chat(s)", changed,
    )


def _report_unshown_owner_requests(context: StartupContext) -> None:
  """Finish shown revisions a crashed or interrupted run left pending.

  Boot has no live writer/sink for these terminal runs. The latest durable run
  supplies their reply root when available; otherwise the explicit end
  fallback is safer than leaving an unanswerable old wording on screen. The
  same show step as every turn end (`stage_turn_end_show`); its commit
  publishes the change to any view already open.

  A chat whose latest run is parked and will resume by itself is left to
  that resumed turn's end, as a park that retries shortly shows nothing
  (showing here would flash the block in just before the resume steps it
  aside). A parked run that waits for the owner is no stopped turn: what it
  asked is shown, but a restart stays unshown, since its wait is bound to
  the run and boot that will verify it, as at a limit park
  (`chat._show_open_owner_requests`).
  """
  from app import models
  from app.chat import continuation_handoff_for_chat
  from app.owner_input_requests import chats_with_unshown_requests, stage_turn_end_show

  recovered = 0
  with SessionLocal() as db:
    for chat_id in chats_with_unshown_requests(db):
      chat = db.get(models.Chat, chat_id)
      if chat is None or chat.pending_question_id is not None:
        continue
      run = (db.query(models.ChatRun).filter(models.ChatRun.chat_id == chat_id)
             .order_by(models.ChatRun.started_at.desc()).first())
      parked = run is not None and run.status in models.CONTINUATION_RUN_STATUSES
      if parked and continuation_handoff_for_chat(db, chat_id)["kind"] == "automatic":
        continue
      if stage_turn_end_show(db, chat, run=None if parked else run, stopped=not parked):
        recovered += 1
      db.commit()
  if recovered:
    context.logger.warning("recovered unshown owner requests in %d chat(s)", recovered)


def _initialize_push(_context: StartupContext) -> None:
  from app.push import init_vapid

  init_vapid()


def _notify_reconciled_chats(context: StartupContext) -> None:
  if not context.manual_reconciled_chats:
    return
  from app.chat import notify_after_reconcile

  with SessionLocal() as db:
    notify_after_reconcile(db, context.manual_reconciled_chats)


async def _wake_completed_delegation_parents(context: StartupContext) -> None:
  """Wake parents whose delegation child settled while the process was down.

  Runs after reconcile so a child that will auto-resume is still `resuming`/
  `running` (not wake-eligible) and is skipped; a child that genuinely
  completed while away wakes its parent. Best-effort and retry-latched.
  """
  from app.delegations import wake_parents_for_completed_delegations

  try:
    result = await wake_parents_for_completed_delegations()
    if result.woken_parents:
      context.logger.info(
        "woke %d parent chat(s) for completed-while-away delegations",
        result.woken_parents,
      )
  except Exception:
    context.logger.warning(
      "delegation parent-wake reconcile skipped", exc_info=True,
    )


async def _reconcile_unstarted_delegations(context: StartupContext) -> None:
  """Close the persisted-intent to first-ChatRun crash window."""
  from app.delegations import reconcile_unstarted_delegations

  count = await reconcile_unstarted_delegations()
  if count:
    context.logger.info("started %d persisted delegation(s)", count)


async def _install_bootstrap_apps(context: StartupContext) -> None:
  from app.bootstrap import ensure_bootstrap_apps_installed

  with SessionLocal() as db:
    outcome = await ensure_bootstrap_apps_installed(db)
  # A rate limit or slow transfer must not leave the instance without its
  # default apps until the next restart: the runtime supervisors retry them.
  context.bootstrap_retry = outcome if outcome.pending else None


def _announce_setup_code(context: StartupContext) -> None:
  """Print the one-time owner setup code while a self-hosted instance has none."""
  from app import models, setup_code
  from app.config import get_settings

  if get_settings().mobius_sso_enabled:
    return
  with SessionLocal() as db:
    if db.query(models.Owner).first() is not None:
      setup_code.retire()
      return
  setup_code.current(announce=True)


def _reconcile_app_cron(context: StartupContext) -> None:
  from app.routes.app_schedules import reconcile_app_cron_supervision

  with SessionLocal() as db:
    count, warnings, infrastructure_ready = reconcile_app_cron_supervision(db)
  if count:
    context.logger.info("supervised %d app cron schedule(s)", count)
  for warning in warnings:
    context.logger.warning("app cron supervision skipped: %s", warning)
  if infrastructure_ready:
    ready = Path(context.settings.data_dir) / "run" / "app-cron-supervision-ready"
    ready.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(ready, f"{context.boot_id}\n")


def _route_diagnostics_to_chat_log(_context: StartupContext) -> None:
  from app.chat_logging import get_chat_log_handler

  # The `app.*` loggers below inherit the shared handler that
  # `chat_logging.install_platform_warning_log` puts on `app`; attaching it to
  # them as well would write each record twice. Only their level is set here.
  for name, level in (
    ("app.providers.models", logging.WARNING),
    # Shared helper hosts: starts, exits with stderr, reseeds, and dispatches
    # that never start a helper are otherwise lost with the process output.
    ("app.helper_hosts", logging.INFO),
    ("app.claude_helper_host", logging.INFO),
    # Update phases, durations, local-test verdicts and client disconnects:
    # the progress file keeps only the latest phase.
    ("app.platform_update", logging.INFO),
    # One summary line per boot; the full step list is in boot-timings.jsonl.
    ("app.boot_timing", logging.INFO),
    # One line per periodic cache pass: whether it achieves anything is the
    # evidence the sweep exists to produce.
    ("app.idle_cache_sweep", logging.INFO),
  ):
    logging.getLogger(name).setLevel(level)
  # Outside `app`, so it needs the handler itself.
  memory = logging.getLogger("moebius.memory")
  handler = get_chat_log_handler()
  if handler not in memory.handlers:
    memory.addHandler(handler)
  memory.setLevel(logging.INFO)


def _capture_platform_activation_snapshot(context: StartupContext) -> None:
  """Persist a ready-boot receipt only after DB and writer startup work."""
  from app.platform_restart import capture_ready_boot_snapshot
  from app.chat_writer import Barrier, get_writer, wait_ack

  # Cross the actor itself rather than sampling its just-started thread. A
  # transient startup race must not leave this otherwise healthy boot forever
  # recorded as not ready.
  wait_ack(get_writer().submit(Barrier()))
  with SessionLocal() as db:
    capture_ready_boot_snapshot(db, boot_id=context.boot_id)


# Joins the skills reconcile that the first process task started. A named
# constant because the plan also runs it when it cuts the database phase short.
_JOIN_PLATFORM_SKILLS = StartupTask("reconcile platform skills", _reconcile_platform_skills)

PROCESS_STARTUP_TASKS = (
  StartupTask("start platform skills reconcile", _start_platform_skills_reconcile),
  StartupTask("refresh pm-commit launcher", _refresh_commit_launcher),
  StartupTask("validate provider defaults", _validate_provider_defaults),
  StartupTask("check Codex SDK pin", _check_codex_sdk_pin),
  StartupTask(
    "check agent settings are readable",
    _check_agent_settings_readable,
    database_failure_reason="agent_settings_unreadable",
  ),
  StartupTask(
    "sweep Codex provider sessions",
    _sweep_codex_provider_sessions,
  ),
  StartupTask(
    "configure Claude settings defaults",
    _configure_claude_settings_defaults,
  ),
  StartupTask("migrate saved theme", _migrate_saved_theme),
  StartupTask(
    "initialize database",
    _initialize_database,
  ),
)


DATABASE_STARTUP_TASKS = (
  StartupTask(
    "verify app identity cutover",
    _verify_app_identity_cutover,
    database_failure_reason="app_identity_cutover_incomplete",
  ),
  # Before anything mints a token: a boot on another launcher than the
  # sessions came from signs everyone out first.
  StartupTask("settle launcher sessions", _settle_launcher_sessions),
  StartupTask("refresh service token", _refresh_service_token),
  # Transcript migrations below are writer domain commands. Start ownership as
  # soon as the schema and required identity cutover exist; later startup
  # failures still fail open exactly as they did when the writer started near
  # the end of the plan.
  StartupTask("start chat writer", _start_chat_writer),
  StartupTask(
    "backfill active assistant identities",
    _backfill_active_assistant_identities,
  ),
  StartupTask("recover co-editing sessions", _recover_text_sessions),
  StartupTask("purge expired chat tombstones", _purge_expired_chats),
  StartupTask("backfill prompt snapshots", _backfill_prompt_snapshots),
  # Everything above is independent of the skills files; the swap and every
  # later task may not be (see _start_platform_skills_reconcile).
  _JOIN_PLATFORM_SKILLS,
  # A checkout that cannot be placed relative to its update must not resume
  # work (images without the boot transaction reach this path).
  StartupTask(
    "complete platform update swap",
    _complete_platform_swap,
    database_failure_reason="platform_update_swap_unplaced",
  ),
  StartupTask("read restart authorization", _read_restart_authorization),
  StartupTask("freeze legacy app runtimes", _freeze_legacy_app_runtimes),
  StartupTask("remove legacy app engine homes", _remove_legacy_app_engine_homes),
  StartupTask("import Subagents app choices", _import_subagents_app_choices),
  StartupTask(
    "interrupt legacy read helpers",
    _interrupt_legacy_read_helpers,
    database_failure_reason="legacy_helper_cutover_incomplete",
  ),
  StartupTask(
    "reconcile startup chats",
    _reconcile_startup_chats,
    checkpoint="startup_state_reconciled",
  ),
  StartupTask("reconcile agent lifecycle", _reconcile_agent_lifecycle),
  StartupTask("reap staging bundles", _reap_staging_bundles),
  StartupTask("sweep app Git transfers", _sweep_git_transfers),
  StartupTask("sweep contribution Git scratch", _sweep_contribution_git_scratch),
  StartupTask(
    "revoke orphaned project publications",
    _revoke_orphaned_project_publications,
  ),
  StartupTask(
    "reconcile compiled bundles",
    _reconcile_compiled_bundles,
    checkpoint="startup_bundles_reconciled",
  ),
  StartupTask(
    "retire integrated app provenance",
    _retire_integrated_provenance,
    checkpoint="startup_app_provenance_retired",
  ),
  StartupTask("initialize push", _initialize_push),
  StartupTask("notify reconciled chats", _notify_reconciled_chats),
  StartupTask("report unshown owner requests", _report_unshown_owner_requests),
  StartupTask(
    "wake completed delegation parents",
    _wake_completed_delegation_parents,
  ),
  StartupTask(
    "install bootstrap apps",
    _install_bootstrap_apps,
    checkpoint="startup_apps_bootstrapped",
  ),
  StartupTask(
    "reconcile unstarted delegations",
    _reconcile_unstarted_delegations,
  ),
  StartupTask("announce owner setup code", _announce_setup_code),
  StartupTask(
    "reconcile app cron supervision",
    _reconcile_app_cron,
    checkpoint="startup_metadata_reconciled",
  ),
  StartupTask(
    "route diagnostics to chat log",
    _route_diagnostics_to_chat_log,
    checkpoint="startup_app_source_ready",
  ),
  # After every fallible startup step: this server loaded the late
  # edits merged back at boot, so the swap no longer needs its rollback.
  StartupTask("confirm platform update swap", _confirm_platform_swap_loaded),
  # Only once the version stays: an agent may change apps to fit it. Fails quietly.
  StartupTask("check apps' parts of Möbius", _check_app_parts),
)
