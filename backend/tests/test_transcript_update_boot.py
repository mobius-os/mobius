"""The update's first boot: recovery, sweeps, resumed turns and helper reads.

These began as reproductions in the update-path audit (F1) and the helper
isolation review (R-A), when chats written by the previous release had to be
converted before they could be read. Every chat is read from its rows now, so
each scenario simply works on the boot an update starts.
"""

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app import chat as chat_mod, models, startup
from app.chat_writer import create_chat
from app.config import get_settings
from app.database import SessionLocal
from tests.test_drain_for_restart import _live_turn, _run, _seed


def _seed_helper(parent="up-parent", child="up-child"):
  with SessionLocal() as db:
    db.add(create_chat(id=parent, title="Parent", provider="codex",
                       messages=[{"role": "user", "content": "coordinate"}]))
    db.add(models.ChatRun(id=f"{parent}-run", root_run_id=f"{parent}-run",
                          chat_id=parent, status="running", provider="codex"))
    db.add(create_chat(id=child, title="Helper", provider="codex",
                       messages=[{"role": "user", "content": "task"},
                                 {"role": "assistant", "content": "done",
                                  "blocks": [{"type": "text", "content": "report"}]}]))
    db.add(models.Delegation(
      id=f"{child}-deleg", parent_chat_id=parent, parent_root_run_id=f"{parent}-run",
      task_key="t", child_chat_id=child, provider="codex", scope="write", cwd="/data",
      startup_prompt="task", prompt_sha256=hashlib.sha256(b"task").hexdigest(),
      notify_parent_on_complete=True))
    db.commit()


def _boot_context():
  return startup.StartupContext(
    app=SimpleNamespace(state=SimpleNamespace(reconciliation_failed=False)),
    settings=get_settings(), boot_id="transcript-update-boot",
    init_db=startup.DatabaseBootResult,
    install_pm_commit_launcher=lambda _s, _t: False,
    assert_provider_defaults=lambda _n: None,
    logger=logging.getLogger("test.transcript.update.boot"),
  )


@pytest.mark.asyncio
async def test_first_boot_recovers_a_running_turn_an_orphan_and_a_helper(caplog, monkeypatch):
  """A turn running across the update, an auto-resume orphan and an attached
  helper, behind 200 earlier chats."""
  cid, nonce = "boot-running-turn", "boot-nonce"
  _seed(cid, messages=[
    {"role": "user", "content": "do work", "ts": 1},
    {"role": "assistant", "content": "partial", "ts": 2,
     "blocks": [{"type": "text", "content": "partial"}]},
  ])
  with SessionLocal() as db:
    db.get(models.ChatRun, f"rt-{cid}").restart_nonce = nonce
    db.add(create_chat(id="boot-orphan", title="o", messages=[{"role": "user", "content": "go", "ts": 1}]))
    db.add(models.ChatRun(id=f"{chat_mod._AUTO_RESUME_RUN_PREFIX}boot-orphan", chat_id="boot-orphan",
                          status="running", provider="claude",
                          started_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=5)))
    db.commit()
  _seed_helper("boot-parent", "boot-child")
  for i in range(200):
    with SessionLocal() as db:
      db.add(create_chat(id=f"aaa-{i:04d}", title="x",
                         messages=[{"role": "user", "content": "x" * 2000, "ts": 1}]))
      db.commit()
  monkeypatch.setattr(startup, "PROCESS_STARTUP_TASKS", ())
  monkeypatch.setattr(startup, "DATABASE_STARTUP_TASKS", tuple(
    startup.StartupTask("read restart authorization",
                        lambda ctx: setattr(ctx, "restart_authorization", nonce))
    if task.name == "read restart authorization" else task
    for task in startup.DATABASE_STARTUP_TASKS
    if task.name != "verify app identity cutover"))
  context = _boot_context()
  with caplog.at_level(logging.WARNING):
    result = await startup.run_startup_plan(context)
    assert result.serviceable
    assert not context.failed_tasks
    # A resumed coordinator reads its helper on the event loop.
    from app.delegations import active_parent_context
    with SessionLocal() as db:
      assert "boot-child-deleg" in active_parent_context(db, "boot-parent", "boot-parent-run")
  assert _run(cid)["status"] == "parked"


@pytest.mark.asyncio
async def test_one_orphan_never_blocks_every_restart_resume(monkeypatch):
  from app.runner_registry import registry
  cid, nonce = "sweep-park-a", "sweep-nonce"
  _, sink, _handle = _live_turn(cid)
  await chat_mod.drain_all_for_restart(restart_nonce=nonce)
  assert _run(cid)["status"] == "parked"
  registry.reset_for_tests()
  chat_mod.unregister_active_sink(cid, sink)
  chat_mod._park_handoffs.clear()
  chat_mod.draining = False
  with SessionLocal() as db:
    db.add(create_chat(id="sweep-orphan-b", title="b", messages=[{"role": "user", "content": "go", "ts": 1}]))
    db.add(models.ChatRun(id=f"{chat_mod._AUTO_RESUME_RUN_PREFIX}orphan-b", chat_id="sweep-orphan-b",
                          status="running", provider="claude",
                          started_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=5)))
    db.commit()
  scheduled = []

  async def record(chat_id, park_token=None, *, restart_authorization=None):
    scheduled.append(chat_id)
    return True

  monkeypatch.setattr(chat_mod, "_auto_resume_chat", record)
  with SessionLocal() as db:
    await chat_mod.sweep_reset_parks(db, restart_authorization=nonce)
  assert cid in scheduled


@pytest.mark.asyncio
async def test_a_failing_orphan_candidate_is_isolated(monkeypatch):
  from app.runner_registry import registry
  cid, nonce = "sweep-park-c", "sweep-nonce-c"
  _, sink, _handle = _live_turn(cid)
  await chat_mod.drain_all_for_restart(restart_nonce=nonce)
  registry.reset_for_tests()
  chat_mod.unregister_active_sink(cid, sink)
  chat_mod._park_handoffs.clear()
  chat_mod.draining = False
  with SessionLocal() as db:
    db.add(create_chat(id="sweep-bad", title="b", messages=[]))
    db.add(models.ChatRun(id=f"{chat_mod._AUTO_RESUME_RUN_PREFIX}bad", chat_id="sweep-bad",
                          status="running", provider="claude",
                          started_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=5)))
    db.commit()
  real = chat_mod._auto_resume_recovery

  def failing(db, chat, physical):
    if physical.chat_id == "sweep-bad":
      raise RuntimeError("one bad candidate")
    return real(db, chat, physical)

  monkeypatch.setattr(chat_mod, "_auto_resume_recovery", failing)
  scheduled = []

  async def record(chat_id, park_token=None, *, restart_authorization=None):
    scheduled.append(chat_id)
    return True

  monkeypatch.setattr(chat_mod, "_auto_resume_chat", record)
  with SessionLocal() as db:
    await chat_mod.sweep_reset_parks(db, restart_authorization=nonce)
  assert cid in scheduled


@pytest.mark.asyncio
async def test_a_resumed_parent_turn_reads_its_helpers():
  from app.delegations import active_parent_context
  _seed_helper()
  with SessionLocal() as db:
    assert "up-child-deleg" in active_parent_context(db, "up-parent", "up-parent-run")


def test_an_event_loop_reader_of_a_helper_just_works():
  """R-A's regression: no reader has to remember to do anything first."""
  import asyncio

  from app.delegations import derived_status
  _seed_helper()

  async def on_loop():
    with SessionLocal() as db:
      return derived_status(db, db.get(models.Delegation, "up-child-deleg"))[2]

  assert asyncio.run(on_loop()) == "report"
