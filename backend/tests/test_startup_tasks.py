import logging
import time
from types import SimpleNamespace

import pytest

import app.startup as startup
from app import boot_timing
from app.boot_timing import BootStopwatch
from app.startup import (
  DatabaseBootResult,
  StartupContext,
  StartupTask,
  run_startup_plan,
  run_startup_tasks,
)


def context():
  return StartupContext(
    app=SimpleNamespace(state=SimpleNamespace()),
    settings=SimpleNamespace(data_dir="/tmp"),
    boot_id="test-boot",
    init_db=DatabaseBootResult,
    install_pm_commit_launcher=lambda _source, _target: False,
    assert_provider_defaults=lambda _names: None,
    logger=logging.getLogger("test.startup"),
  )


@pytest.mark.asyncio
async def test_best_effort_startup_failure_is_named_and_does_not_stop_plan(
  caplog,
):
  events = []

  def fail(_context):
    events.append("failed")
    raise RuntimeError("optional unavailable")

  async def continue_boot(_context):
    events.append("continued")

  ctx = context()
  with caplog.at_level(logging.ERROR, logger="test.startup"):
    await run_startup_tasks(ctx, (
      StartupTask("optional repair", fail),
      StartupTask("next repair", continue_boot),
    ))

  assert events == ["failed", "continued"]
  assert "startup task optional repair failed" in caplog.text
  # The swallowed failure is recorded on the context (assertable seam), not
  # only emitted to the log — a contract test can now catch a silently skipped
  # task instead of it vanishing.
  assert ctx.failed_tasks == ["optional repair"]


@pytest.mark.asyncio
async def test_checkpoints_record_only_successful_named_outcomes(monkeypatch):
  checkpoints = []
  monkeypatch.setattr(
    startup,
    "record_memory_checkpoint",
    checkpoints.append,
  )

  def fail(_context):
    raise RuntimeError("not complete")

  await run_startup_tasks(context(), (
    StartupTask("failed", fail, checkpoint="failed_checkpoint"),
    StartupTask("complete", lambda _context: None, checkpoint="complete_checkpoint"),
  ))

  assert checkpoints == ["complete_checkpoint"]


@pytest.mark.asyncio
async def test_slow_startup_tasks_are_named_with_their_duration(monkeypatch, caplog):
  """A task that delays readiness is visible in the boot log, failed or not;
  quick tasks add no lines."""
  ctx = context()
  # The boot stopwatch times every task, and its laps are what the log names:
  # one tick when it starts, then one per finished task.
  clock = iter([0.0, 0.1, 24.6, 25.6])
  monkeypatch.setattr(
    boot_timing, "time", SimpleNamespace(monotonic=lambda: next(clock), time=time.time),
  )
  ctx.stopwatch = BootStopwatch()

  def fail(_context):
    raise RuntimeError("optional unavailable")

  with caplog.at_level(logging.INFO, logger="test.startup"):
    await run_startup_tasks(ctx, (
      StartupTask("quick check", lambda _context: None),
      StartupTask("full table scan", lambda _context: None),
      StartupTask("slow failure", fail),
    ))

  timings = [
    record.getMessage() for record in caplog.records
    if " took " in record.getMessage()
  ]
  assert timings == [
    "startup task full table scan took 24.5s",
    "startup task slow failure took 1.0s",
  ]


def test_production_startup_plan_has_explicit_unique_order():
  tasks = startup.PROCESS_STARTUP_TASKS + startup.DATABASE_STARTUP_TASKS
  names = [task.name for task in tasks]

  assert len(names) == len(set(names))
  assert startup.PROCESS_STARTUP_TASKS[-1].name == "initialize database"
  assert names.index("sweep Codex provider sessions") < names.index(
    "configure Claude settings defaults"
  ) < names.index("initialize database")
  assert names.index("check agent settings are readable") < names.index(
    "initialize database"
  )
  assert startup.DATABASE_STARTUP_TASKS[0].name == "verify app identity cutover"
  assert names.index("initialize database") < names.index(
    "verify app identity cutover"
  ) < names.index("start chat writer")
  assert names.index("start chat writer") < names.index(
    "backfill active assistant identities"
  )
  assert names.index("backfill active assistant identities") < names.index(
    "reconcile startup chats"
  )
  assert names.index("start chat writer") < names.index("reconcile startup chats")
  assert names.index("freeze legacy app runtimes") < names.index("reconcile startup chats")
  assert names.index("start chat writer") < names.index(
    "interrupt legacy read helpers"
  ) < names.index("reconcile startup chats")
  cutover = next(task for task in startup.DATABASE_STARTUP_TASKS if task.name == "interrupt legacy read helpers")
  assert cutover.database_failure_reason == "legacy_helper_cutover_incomplete"
  assert names.index("freeze legacy app runtimes") < names.index("reconcile app cron supervision")
  assert names.index("initialize push") < names.index("notify reconciled chats")
  assert names.index("notify reconciled chats") < names.index(
    "report unshown owner requests"
  ) < names.index("wake completed delegation parents")
  assert names.index("install bootstrap apps") < names.index(
    "reconcile app cron supervision"
  )


def test_one_invalid_app_schedule_does_not_disable_cron_infrastructure(
  monkeypatch, tmp_path,
):
  from app.routes import app_schedules

  class EmptySession:
    def __enter__(self):
      return object()

    def __exit__(self, *_args):
      return False

  ctx = context()
  ctx.settings.data_dir = str(tmp_path)
  monkeypatch.setattr(startup, "SessionLocal", EmptySession)
  monkeypatch.setattr(
    app_schedules,
    "reconcile_app_cron_supervision",
    lambda _db: (2, ["bad-app: invalid cadence"], True),
  )

  startup._reconcile_app_cron(ctx)

  assert (tmp_path / "run" / "app-cron-supervision-ready").read_text() == (
    "test-boot\n"
  )
  assert not (tmp_path / "run" / "app-cron-supervision-status.json").exists()


def test_cron_infrastructure_failure_keeps_start_marker_absent(
  monkeypatch, tmp_path,
):
  from app.routes import app_schedules

  class EmptySession:
    def __enter__(self):
      return object()

    def __exit__(self, *_args):
      return False

  ctx = context()
  ctx.settings.data_dir = str(tmp_path)
  monkeypatch.setattr(startup, "SessionLocal", EmptySession)
  monkeypatch.setattr(
    app_schedules,
    "reconcile_app_cron_supervision",
    lambda _db: (0, ["crontab unavailable"], False),
  )

  startup._reconcile_app_cron(ctx)

  assert not (tmp_path / "run" / "app-cron-supervision-ready").exists()


@pytest.mark.asyncio
async def test_claude_config_failure_cannot_suppress_pre_db_codex_reclaim(
  monkeypatch,
):
  import app.provider_session_retention as retention

  events = []

  def sweep(_data_dir):
    events.append("codex-swept")
    return {
      "status": "completed",
      "reclaimed_bytes": 0,
      "removed_files": 0,
      "errors": 0,
    }

  def fail_claude(_data_dir):
    events.append("claude-failed")
    raise OSError("settings disk full")

  monkeypatch.setattr(retention, "sweep_stale_provider_sessions", sweep)
  monkeypatch.setattr(retention, "ensure_claude_settings_defaults", fail_claude)
  tasks = tuple(
    task for task in startup.PROCESS_STARTUP_TASKS
    if task.name in {
      "sweep Codex provider sessions",
      "configure Claude settings defaults",
    }
  )

  ctx = context()
  await run_startup_tasks(ctx, tasks)

  assert events == ["codex-swept", "claude-failed"]
  assert ctx.failed_tasks == ["configure Claude settings defaults"]


@pytest.mark.parametrize(
  ("installed", "failure"),
  [
    ("1.2.3", None),
    ("1.2.2", "openai-codex is 1.2.2 but the Dockerfile pins 1.2.3"),
    (None, "openai-codex is not installed but the Dockerfile pins 1.2.3"),
  ],
)
def test_codex_sdk_pin_check_names_an_image_behind_the_source(
  monkeypatch, tmp_path, installed, failure,
):
  import importlib.metadata

  def version(name):
    assert name == "openai-codex"
    if installed is None:
      raise importlib.metadata.PackageNotFoundError(name)
    return installed

  dockerfile = tmp_path / "Dockerfile"
  dockerfile.write_text("ARG CODEX_SDK_VERSION=1.2.3\n")
  monkeypatch.setattr(startup, "_DOCKERFILE", dockerfile)
  monkeypatch.setattr(importlib.metadata, "version", version)

  if failure is None:
    startup._check_codex_sdk_pin(context())
  else:
    with pytest.raises(RuntimeError, match=failure):
      startup._check_codex_sdk_pin(context())


def test_codex_sdk_pin_check_skips_the_baked_fallback_platform(
  monkeypatch, tmp_path,
):
  monkeypatch.setattr(startup, "_DOCKERFILE", tmp_path / "Dockerfile")

  startup._check_codex_sdk_pin(context())


@pytest.mark.asyncio
async def test_unreadable_agent_settings_stop_the_boot_before_the_database(
  tmp_path, monkeypatch,
):
  settings = tmp_path / "shared" / "agent-settings.json"
  check = next(
    task for task in startup.PROCESS_STARTUP_TASKS
    if task.name == "check agent settings are readable"
  )
  reached = []
  plan = (check, StartupTask("initialize database", lambda _context: reached.append(1)))

  async def boot():
    ctx = context()
    ctx.settings.data_dir = str(tmp_path)
    await run_startup_tasks(ctx, plan)
    return ctx.database_boot

  # A new install has no settings, and malformed ones have always been empty.
  assert (await boot()).serviceable
  settings.parent.mkdir()
  settings.write_bytes(b"\xff{not json")
  assert (await boot()).serviceable
  assert reached == [1, 1]

  settings.write_text('{"model_providers_enabled": {"mobius": false}}', encoding="utf-8")

  def unreadable(_path):
    raise PermissionError("unreadable restored settings")

  monkeypatch.setattr(startup.Path, "read_bytes", unreadable)
  verdict = await boot()
  assert verdict.failure_reason == "agent_settings_unreadable"
  assert reached == [1, 1]


@pytest.mark.asyncio
async def test_schema_mismatch_skips_the_entire_database_startup_phase(
  monkeypatch, caplog,
):
  events = []
  startup_context = context()
  startup_context.init_db = lambda: DatabaseBootResult(
    schema_gaps=("apps.paused_capabilities",),
  )
  monkeypatch.setattr(startup, "PROCESS_STARTUP_TASKS", (
    StartupTask("initialize database", startup._initialize_database),
  ))
  monkeypatch.setattr(startup, "DATABASE_STARTUP_TASKS", (
    StartupTask("must not run", lambda _context: events.append("database")),
  ))
  checkpoints = []
  monkeypatch.setattr(startup, "record_memory_checkpoint", checkpoints.append)

  with caplog.at_level(logging.CRITICAL, logger="test.startup"):
    result = await run_startup_plan(startup_context)

  assert result.serviceable is False
  assert startup_context.database_boot.schema_gaps == (
    "apps.paused_capabilities",
  )
  assert events == []
  assert checkpoints == [
    "startup_database_checked",
    "startup_database_degraded",
  ]
  assert "skipped 1 database task" in caplog.text


@pytest.mark.asyncio
async def test_database_initialization_failure_enters_bounded_degraded_boot(
  monkeypatch, caplog,
):
  events = []
  startup_context = context()

  def fail_init():
    raise RuntimeError("broken migration")

  startup_context.init_db = fail_init
  monkeypatch.setattr(startup, "PROCESS_STARTUP_TASKS", (
    StartupTask("initialize database", startup._initialize_database),
  ))
  monkeypatch.setattr(startup, "DATABASE_STARTUP_TASKS", (
    StartupTask("must not run", lambda _context: events.append("database")),
  ))
  checkpoints = []
  monkeypatch.setattr(startup, "record_memory_checkpoint", checkpoints.append)

  with caplog.at_level(logging.CRITICAL, logger="test.startup"):
    result = await run_startup_plan(startup_context)

  assert result == DatabaseBootResult(
    failure_reason="database_initialization_failed",
  )
  assert events == []
  assert checkpoints == [
    "startup_database_checked",
    "startup_database_degraded",
  ]
  assert "database initialization failed: broken migration" in caplog.text


@pytest.mark.asyncio
async def test_schema_safe_boot_runs_the_database_startup_phase(monkeypatch):
  events = []
  monkeypatch.setattr(startup, "PROCESS_STARTUP_TASKS", (
    StartupTask("process", lambda _context: events.append("process")),
  ))
  monkeypatch.setattr(startup, "DATABASE_STARTUP_TASKS", (
    StartupTask("database", lambda _context: events.append("database")),
  ))

  result = await run_startup_plan(context())

  assert result.serviceable is True
  assert events == ["process", "database"]


@pytest.mark.asyncio
async def test_server_start_applies_the_running_checkouts_skill_templates(
  tmp_path, monkeypatch,
):
  # Templates follow the served source: the startup plan runs this checkout's
  # reconciler, so a template-only release needs a restart, not a new image.
  assert "start platform skills reconcile" in [
    task.name for task in startup.PROCESS_STARTUP_TASKS
  ]
  assert "reconcile platform skills" in [
    task.name for task in startup.DATABASE_STARTUP_TASKS
  ]
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  build_info = tmp_path / "build-info.json"
  build_info.write_text('{"image_inputs": {"backend/scripts/entrypoint.sh": "x"}}')
  monkeypatch.setenv("MOBIUS_BUILD_INFO_PATH", str(build_info))
  ctx = context()

  startup._start_platform_skills_reconcile(ctx)
  await startup._reconcile_platform_skills(ctx)

  seeds = startup._SKILL_RECONCILER.parent / "seed-skills"
  installed = tmp_path / "shared" / "skills"
  for seed in seeds.glob("*.md"):
    assert (installed / seed.name).read_bytes() == seed.read_bytes()
  assert (installed / ".seed-skills.json").is_file()


@pytest.mark.asyncio
async def test_an_image_that_still_reconciles_skills_keeps_the_job(
  tmp_path, monkeypatch,
):
  # Running both reconcilers would let the image's older seeds retire and
  # revert templates this checkout adds, on every restart.
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  build_info = tmp_path / "build-info.json"
  build_info.write_text(
    '{"image_inputs": {"backend/scripts/init_skills.py": "x"}}'
  )
  monkeypatch.setenv("MOBIUS_BUILD_INFO_PATH", str(build_info))
  ctx = context()

  startup._start_platform_skills_reconcile(ctx)
  await startup._reconcile_platform_skills(ctx)

  assert ctx.platform_skills is None
  assert not (tmp_path / "shared" / "skills").exists()
