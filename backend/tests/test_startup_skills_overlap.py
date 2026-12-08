"""The skills reconcile overlaps other boot work, but never what touches its files.

The reconciler is its own process and reads and writes only /data/shared/skills,
its sidecars and the checkout's Git history. Boot starts it first and joins it
before the platform update swap (which rewrites the checkout it reads) and
before any app install (which runs the same reconcile under an in-process lock
the subprocess cannot hold).
"""

import logging
from types import SimpleNamespace

import pytest

import app.startup as startup
from app.startup import (
  DatabaseBootResult,
  StartupContext,
  StartupTask,
  run_startup_plan,
  run_startup_tasks,
)

FAKE_RECONCILER = """\
import os, sys, time
from pathlib import Path

release = os.environ.get("FAKE_SKILLS_RELEASE")
while release and not Path(release).exists():
  time.sleep(0.01)
print(os.environ.get("FAKE_SKILLS_OUTPUT", "reconciled"))
Path(os.environ["FAKE_SKILLS_DONE"]).write_text("done")
sys.exit(int(os.environ.get("FAKE_SKILLS_EXIT", "0")))
"""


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


@pytest.fixture
def fake_reconciler(tmp_path, monkeypatch):
  """A stand-in reconciler that waits for a release file, then reports."""
  script = tmp_path / "fake_init_skills.py"
  script.write_text(FAKE_RECONCILER)
  build_info = tmp_path / "build-info.json"
  build_info.write_text('{"image_inputs": {"backend/scripts/entrypoint.sh": "x"}}')
  monkeypatch.setenv("MOBIUS_BUILD_INFO_PATH", str(build_info))
  monkeypatch.setenv("FAKE_SKILLS_DONE", str(tmp_path / "done"))
  monkeypatch.setattr(startup, "_SKILL_RECONCILER", script)
  return SimpleNamespace(
    release=tmp_path / "release", done=tmp_path / "done", monkeypatch=monkeypatch,
  )


def test_skills_reconcile_starts_first_and_joins_before_anything_that_touches_its_files():
  names = [
    task.name for task in
    startup.PROCESS_STARTUP_TASKS + startup.DATABASE_STARTUP_TASKS
  ]
  join = names.index("reconcile platform skills")

  assert names.index("start platform skills reconcile") == 0
  # Independent work it overlaps.
  assert names.index("initialize database") < join
  assert names.index("backfill prompt snapshots") < join
  # The swap rewrites the checkout the reconciler reads; installs, app update
  # batches and compiled-bundle work may sync app skills into the same files.
  for dependent in (
    "complete platform update swap", "freeze legacy app runtimes",
    "reconcile startup chats", "reconcile compiled bundles",
    "install bootstrap apps", "reconcile app cron supervision",
  ):
    assert join < names.index(dependent), dependent


@pytest.mark.asyncio
async def test_start_does_not_wait_for_the_reconciler_and_join_reports_its_output(
  fake_reconciler, caplog,
):
  caplog.set_level(logging.INFO, logger="test.startup")
  ctx = context()

  startup._start_platform_skills_reconcile(ctx)

  assert ctx.platform_skills.process.poll() is None  # Still running: not awaited.
  fake_reconciler.release.write_text("go")
  await startup._reconcile_platform_skills(ctx)

  assert ctx.platform_skills is None
  assert fake_reconciler.done.read_text() == "done"
  assert "reconciled" in caplog.text


@pytest.mark.asyncio
async def test_a_failing_reconciler_is_a_named_swallowed_task_failure(
  fake_reconciler, monkeypatch, caplog,
):
  caplog.set_level(logging.INFO, logger="test.startup")
  monkeypatch.setenv("FAKE_SKILLS_EXIT", "3")
  monkeypatch.setenv("FAKE_SKILLS_OUTPUT", "init_skills: sidecar unreadable")
  ctx = context()

  await run_startup_tasks(ctx, (
    startup.PROCESS_STARTUP_TASKS[0], startup._JOIN_PLATFORM_SKILLS,
  ))

  assert ctx.failed_tasks == ["reconcile platform skills"]
  assert "init_skills: sidecar unreadable" in caplog.text
  assert "skill reconciler exited 3" in caplog.text


@pytest.mark.asyncio
async def test_a_reconciler_past_its_time_limit_is_killed(
  fake_reconciler, monkeypatch,
):
  monkeypatch.setattr(startup, "_SKILL_RECONCILE_TIMEOUT_SECONDS", 0)
  monkeypatch.setenv("FAKE_SKILLS_RELEASE", str(fake_reconciler.release))
  ctx = context()
  startup._start_platform_skills_reconcile(ctx)
  process = ctx.platform_skills.process

  with pytest.raises(startup.subprocess.TimeoutExpired):
    await startup._reconcile_platform_skills(ctx)

  assert process.poll() is not None
  assert not fake_reconciler.done.exists()


@pytest.mark.asyncio
async def test_a_plan_cut_short_by_the_database_still_reaps_the_reconciler(
  fake_reconciler, monkeypatch,
):
  def database_unusable(ctx):
    ctx.database_boot = DatabaseBootResult(failure_reason="database_broken")

  monkeypatch.setattr(startup, "PROCESS_STARTUP_TASKS", (
    startup.PROCESS_STARTUP_TASKS[0],
    StartupTask("initialize database", database_unusable),
  ))
  monkeypatch.setattr(startup, "DATABASE_STARTUP_TASKS", (
    StartupTask("never runs", lambda _ctx: pytest.fail("database phase ran")),
  ))
  ctx = context()

  result = await run_startup_plan(ctx)

  assert result.serviceable is False
  assert ctx.platform_skills is None
  assert fake_reconciler.done.read_text() == "done"


@pytest.mark.asyncio
async def test_a_plan_without_the_start_task_has_nothing_to_join(monkeypatch):
  monkeypatch.setattr(startup, "PROCESS_STARTUP_TASKS", ())
  monkeypatch.setattr(startup, "DATABASE_STARTUP_TASKS", (
    startup._JOIN_PLATFORM_SKILLS,
  ))
  ctx = context()

  result = await run_startup_plan(ctx)

  assert result.serviceable is True
  assert ctx.failed_tasks == []
