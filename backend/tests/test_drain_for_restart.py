"""Drain-gated restart (design §2.2, DrainForRestart path).

Locks in the five contracts that distinguish a restart-drain from a Stop:

  (a) DrainForRestart PRESERVES pending_messages and moves the exact run to a
      due restart park, while stop_chat_for CLEARS the queue (contrast).
  (b) The drain persists the "paused for a platform update" note WITHOUT losing
      the accumulated partial blocks.
  (c) Generic boot reconciliation stays manual; display text alone never
      manufactures planned-restart intent.
  (d) A send arriving while draining QUEUES instead of starting a turn.
  (e) Stop/finalize failures retain authenticated exact-run intent, and startup
      converts every opted fallback to the same immediate continuation path.
"""
from app.chat_writer import create_chat

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app import chat as chat_mod
from app import models
from app.broadcast import create_broadcast
from app.chat_writer import Barrier, get_writer
from app.chat_transcript import materialized_messages
from app.database import SessionLocal
from app.runner_registry import RunnerKind, registry


class _Handle:
  def __init__(self, chat_id: str, *, stops: bool = True):
    self.chat_id = chat_id
    self.kind = RunnerKind.CLAUDE_SDK
    self.stop_calls = 0
    self._stops = stops

  async def stop(self, timeout: float = 2.0) -> bool:
    del timeout
    self.stop_calls += 1
    if self._stops:
      registry.unregister(self.chat_id, self.kind)
    return self._stops


def _drain_writer():
  get_writer().submit(Barrier()).result(timeout=5)


def _seed(chat_id: str, *, pending=None, messages=None):
  db = SessionLocal()
  try:
    started = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=30)
    db.add(create_chat(
      id=chat_id,
      title="t",
      messages=messages or [{"role": "user", "content": "do work", "ts": 1}],
      pending_messages=pending or [],
      session_id="sess",
      provider="claude",
    ))
    db.add(models.ChatRun(
      id=f"rt-{chat_id}",
      chat_id=chat_id,
      status="running",
      provider="claude",
      started_at=started,
    ))
    db.commit()
  finally:
    db.close()


def _chat(chat_id: str):
  db = SessionLocal()
  try:
    row = db.query(models.Chat).filter(models.Chat.id == chat_id).first()
    from app.run_state import has_running_run
    return {
      "messages": materialized_messages(row),
      "pending": list(row.pending_messages or []),
      "pending_question_id": row.pending_question_id,
      "active_assistant_message_id": row.active_assistant_message_id,
      "running_status": "running" if has_running_run(db, chat_id) else None,
    }
  finally:
    db.close()


def _run(chat_id: str):
  db = SessionLocal()
  try:
    row = db.query(models.ChatRun).filter(
      models.ChatRun.chat_id == chat_id,
    ).order_by(models.ChatRun.started_at.desc()).first()
    if row is None:
      return None
    return {
      "status": row.status,
      "parked_until": row.parked_until,
      "park_reason": row.park_reason,
      "restart_nonce": row.restart_nonce,
    }
  finally:
    db.close()


def _live_turn(chat_id: str, *, pending=None, partial="partial answer"):
  """A live turn with a registered handle + sink, mid-stream (a real partial
  accumulated INTO the sink so the drain's finalize can preserve it)."""
  _seed(chat_id, pending=pending)
  # Streaming output means the provider already received this turn's input.
  with SessionLocal() as db:
    db.get(models.ChatRun, f"rt-{chat_id}").provider_execution_admitted = True
    db.commit()
  bc = create_broadcast(chat_id)
  sink = chat_mod._ChatEventSink(bc, chat_id, run_token=f"rt-{chat_id}")
  chat_mod.register_active_sink(chat_id, sink)
  if partial:
    sink.publish({"type": "text", "content": partial})
  handle = _Handle(chat_id)
  registry.register(handle)
  return bc, sink, handle


def _delegated_live_turn(chat_id: str, *, pending=None):
  """One live app-attributed turn backed by an active Delegation."""
  bc, sink, handle = _live_turn(chat_id, pending=pending)
  with SessionLocal() as db:
    app = models.App(
      slug=f"restart-helper-{chat_id}",
      source_dir=f"/tmp/mobius-tests/restart-helper-{chat_id}",
      name="Subagents",
      description="",
      jsx_source="",
    )
    db.add(app)
    db.flush()
    app_id = app.id
    db.add(create_chat(
      id=f"parent-{chat_id}", title="Parent", messages=[], provider="claude",
    ))
    child = db.get(models.Chat, chat_id)
    child.created_by_app_id = app_id
    physical = db.get(models.ChatRun, f"rt-{chat_id}")
    physical.initiated_by_app_id = app_id
    db.add(models.Delegation(
      id=f"delegation-{chat_id}",
      app_id=app_id,
      parent_chat_id=f"parent-{chat_id}",
      parent_root_run_id=f"parent-root-{chat_id}",
      task_key=f"restart-{chat_id}",
      child_chat_id=chat_id,
      provider="claude",
      model="claude-sonnet-4-6",
      effort="high",
      scope="write",
      cwd="/data/platform",
      prompt_sha256=hashlib.sha256(b"do work").hexdigest(),
    ))
    db.commit()
  return bc, sink, handle, app_id


def _run_drain():
  return asyncio.run(chat_mod.drain_all_for_restart(
    restart_nonce="restart-nonce-drain",
  ))


# -- (b) the drain persists the paused note + preserves partials --------------

def test_drain_persists_paused_note_and_preserves_partials():
  _, _, handle = _live_turn("drain-note-1")

  drained = _run_drain()
  _drain_writer()

  assert drained == [{
    "chat_id": "drain-note-1",
    "run_token": "rt-drain-note-1",
  }]
  assert handle.stop_calls == 1
  state = _chat("drain-note-1")
  blocks = state["messages"][-1]["blocks"]
  # The streamed partial survives...
  assert any(
    b.get("type") == "text" and b.get("content") == "partial answer"
    for b in blocks
  )
  # ...and the paused note is appended.
  assert any(
    b.get("type") == "error"
    and b.get("message") == chat_mod.PAUSED_FOR_RESTART_MESSAGE
    for b in blocks
  )
  # The exact run, not the display text, is the durable restart intent.
  assert _run("drain-note-1")["status"] == "parked"
  assert _run("drain-note-1")["park_reason"] == "restart"
  assert _run("drain-note-1")["parked_until"] is not None
  assert _run("drain-note-1")["restart_nonce"] == "restart-nonce-drain"


def test_drain_suspends_a_turn_whose_stop_would_end_its_work_for_good():
  """A helper-host agent that is stopped can never be resumed, so a restart
  must suspend it instead; the turn still parks for its continuation."""
  class _SuspendableHandle(_Handle):
    suspend_calls = 0

    async def suspend(self, timeout: float = 2.0) -> bool:
      del timeout
      self.suspend_calls += 1
      registry.unregister(self.chat_id, self.kind)
      return True

  _seed("drain-suspend-1")
  sink = chat_mod._ChatEventSink(
    create_broadcast("drain-suspend-1"), "drain-suspend-1",
    run_token="rt-drain-suspend-1",
  )
  chat_mod.register_active_sink("drain-suspend-1", sink)
  handle = _SuspendableHandle("drain-suspend-1")
  registry.register(handle)

  _run_drain()
  _drain_writer()

  assert (handle.suspend_calls, handle.stop_calls) == (1, 0)
  assert _run("drain-suspend-1")["park_reason"] == "restart"


def test_drain_pause_survives_claude_interrupt_terminal(monkeypatch):
  """Claude reports a provider error while honoring the drain interrupt."""
  cid = "drain-claude-interrupt"
  _, sink, handle = _live_turn(cid)

  async def _stop_with_claude_terminal(timeout=2.0):
    del timeout
    handle.stop_calls += 1
    # This is the terminal result Claude emits after the drain has already
    # published the authoritative, resumable restart pause.
    chat_mod._park_exit(sink, {}, "Execution interrupted.")
    registry.unregister(cid, handle.kind)
    return True

  monkeypatch.setattr(handle, "stop", _stop_with_claude_terminal)

  assert _run_drain() == [{
    "chat_id": cid,
    "run_token": f"rt-{cid}",
  }]
  _drain_writer()

  errors = [
    block for block in _chat(cid)["messages"][-1]["blocks"]
    if block.get("type") == "error"
  ]
  assert errors == [{
    "type": "error",
    "message": chat_mod.PAUSED_FOR_RESTART_MESSAGE,
    "resumable": True,
    "pause": {"kind": "restart"},
  }]


def test_drain_finalizes_running_tool_before_clearing_reconcile_marker():
  cid = "drain-running-tool"
  _, sink, _ = _live_turn(cid, partial="")
  sink.publish({
    "type": "tool_start",
    "tool": "Bash",
    "input": "long command",
    "tool_use_id": "tool-drain-1",
  })

  assert _run_drain() == [{
    "chat_id": cid,
    "run_token": f"rt-{cid}",
  }]
  _drain_writer()

  state = _chat(cid)
  tool = next(
    block for block in state["messages"][-1]["blocks"]
    if block.get("type") == "tool"
  )
  assert tool["status"] == "done"
  assert state["running_status"] is None


# -- (a) DrainForRestart preserves the queue; stop_chat_for holds it ----------

def test_drain_preserves_pending_while_stop_holds_it():
  queued = [{"role": "user", "content": "queued", "ts": 2, "_owner_input_at": "2026-11-06T10:00:00+00:00"}]
  _live_turn("drain-keep", pending=list(queued))
  _live_turn("stop-clear", pending=list(queued))

  # Drain-for-restart: queue intact; exact run moved to a due restart park.
  _run_drain()
  _drain_writer()
  drained_state = _chat("drain-keep")
  assert drained_state["pending"] == queued
  assert drained_state["running_status"] is None
  assert _run("drain-keep")["status"] == "parked"
  assert _run("drain-keep")["park_reason"] == "restart"

  # Stop: the queue stays, held for the owner's next send. The drain above
  # left the process-wide gate set (in production only the restart ends it);
  # this half of the contrast is about a NORMAL worker's Stop.
  chat_mod.draining = False
  db = SessionLocal()
  try:
    asyncio.run(chat_mod.stop_chat_for("stop-clear", db=db))
  finally:
    db.close()
  _drain_writer()
  assert _chat("stop-clear")["pending"] == [{**queued[0], "held": True}]


def test_drain_does_not_promote_the_queue():
  """The queue must NOT be promoted at drain time (that would start a turn while
  the worker is shutting down). The bumped generation makes the turn-end drain
  read STALE_NO_ACTION; here we assert the queue is left untouched."""
  _, sink, _ = _live_turn(
    "drain-nopromote", pending=[{"role": "user", "content": "q", "ts": 2}]
  )
  gen_before = chat_mod.current_run_generation("drain-nopromote")

  _run_drain()
  _drain_writer()

  # Generation bumped (so a racing turn-end drain would read STALE_NO_ACTION).
  assert chat_mod.current_run_generation("drain-nopromote") == gen_before + 1
  # Queue preserved; the chat is flagged as drained-for-restart so its runner's
  # finally leaves the marker set.
  assert _chat("drain-nopromote")["pending"] == [
    {"role": "user", "content": "q", "ts": 2}
  ]
  assert "drain-nopromote" in chat_mod._park_handoffs


def test_drain_park_failure_leaves_authenticated_marker_for_boot_recovery(
  monkeypatch,
):
  cid = "drain-park-failure"
  _live_turn(cid)

  async def _fail_park(*args, **kwargs):
    del args, kwargs
    raise RuntimeError("writer unavailable")

  monkeypatch.setattr(chat_mod, "_park_run_strict", _fail_park)
  assert _run_drain() == [{
    "chat_id": cid,
    "run_token": f"rt-{cid}",
  }]
  _drain_writer()

  assert _chat(cid)["running_status"] == "running"
  assert _run(cid)["status"] == "running"
  assert _run(cid)["restart_nonce"] == "restart-nonce-drain"


def test_drain_stop_timeout_keeps_authenticated_restart_intent():
  """A provider that misses the stop window must still auto-recover on boot."""
  cid = "drain-stop-timeout"
  _seed(cid)
  bc = create_broadcast(cid)
  sink = chat_mod._ChatEventSink(
    bc, cid, run_token=f"rt-{cid}")
  chat_mod.register_active_sink(cid, sink)
  handle = _Handle(cid, stops=False)
  registry.register(handle)

  assert _run_drain() == [{
    "chat_id": cid,
    "run_token": f"rt-{cid}",
  }]
  _drain_writer()

  assert handle.stop_calls == 1
  assert _chat(cid)["running_status"] == "running"
  run = _run(cid)
  assert run["status"] == "running"
  assert run["restart_nonce"] == "restart-nonce-drain"


# -- a turn whose provider has not attached yet --------------------------------

def _starting_turn(chat_id: str) -> int:
  """An admitted turn whose provider has not attached: a run, no handle."""
  _seed(chat_id)
  assert registry.mark_starting(chat_id)
  return registry.current_generation(chat_id)


@pytest.mark.parametrize("admitted", [False, True])
def test_restart_continues_a_starting_turn_with_the_message_it_never_sent(
  monkeypatch, admitted,
):
  """The drain used to skip such a turn, which then waited for a manual Resume.

  A turn can already have crossed the provider-entry boundary without its
  provider attaching. Its prompt never left, so the continuation must carry
  the owner's message, not only "resume the interrupted work".
  """
  from app.chat_writer import PrepareAutoResume

  cid = f"drain-starting-{uuid.uuid4().hex[:8]}"
  interrupted = f"rt-{cid}"
  admitted_gen = _starting_turn(cid)
  with SessionLocal() as db:
    chat = db.get(models.Chat, cid)
    chat.agent_settings_json = {"model": "claude-opus-4-8"}
    chat.live_assistant = {"id": interrupted, "blocks": []}
    db.get(models.ChatRun, interrupted).provider_execution_admitted = admitted
    db.commit()

  assert _run_drain() == [{"chat_id": cid, "run_token": interrupted}]
  _drain_writer()
  run = _run(cid)
  assert (run["status"], run["restart_nonce"]) == ("running", "restart-nonce-drain")
  # Its provider can no longer attach and work into the shutdown.
  assert not registry.register(_Handle(cid), run_generation=admitted_gen)

  # The next boot.
  chat_mod.draining = False
  registry.reset_for_tests()
  with SessionLocal() as db:
    result = chat_mod.reconcile_startup_chats(
      db, restart_authorization="restart-nonce-drain",
    )
  assert cid in result.restart_parks and cid not in result.manual
  started = []

  async def capture(messages, **_kwargs):
    started.append(messages[-1].content)

  monkeypatch.setattr(chat_mod, "run_chat", capture)
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce", lambda: "restart-nonce-drain",
  )
  get_writer().submit(PrepareAutoResume(
    chat_id=cid, run_token=interrupted,
  )).result(timeout=5)

  async def resume():
    resumed = await chat_mod._auto_resume_chat(cid, park_token=interrupted)
    await asyncio.sleep(0)
    return resumed

  assert asyncio.run(resume()) is True
  assert len(started) == 1 and started[0].count("do work") == 1


def test_a_restart_never_marks_an_attempt_with_output_as_unsent():
  """A send reserved as the drain begins can find an older stuck row instead.

  That attempt really ran, so its input and results must not be sent again.
  """
  cid = f"drain-stuck-{uuid.uuid4().hex[:8]}"
  _starting_turn(cid)
  with SessionLocal() as db:
    db.get(models.Chat, cid).live_assistant = {
      "id": f"rt-{cid}", "blocks": [{"type": "text", "content": "partial"}],
    }
    db.get(models.ChatRun, f"rt-{cid}").provider_execution_admitted = True
    db.commit()

  _run_drain()
  with SessionLocal() as db:
    run = db.get(models.ChatRun, f"rt-{cid}")
    assert run.restart_nonce == "restart-nonce-drain"
    assert run.provider_execution_admitted is True


def test_a_turn_promoted_during_the_drain_waits_for_the_next_boot():
  """A turn ending as the drain begins can still promote its queued message."""
  live = f"drain-live-{uuid.uuid4().hex[:8]}"
  late = f"drain-late-{uuid.uuid4().hex[:8]}"
  _bc, _sink, handle = _live_turn(live)
  stop = handle.stop

  async def promote_then_stop(timeout: float = 2.0) -> bool:
    _seed(late)
    assert not await chat_mod._admit_provider_execution(
      late, f"rt-{late}", chat_mod.current_run_generation(late),
    )
    return await stop(timeout)

  handle.stop = promote_then_stop
  assert {item["chat_id"] for item in _run_drain()} == {live, late}
  assert _run(late)["restart_nonce"] == "restart-nonce-drain"
  assert _run(live)["status"] == "parked"


@pytest.mark.parametrize("stopped_first", [True, False])
def test_restart_never_continues_a_starting_turn_the_owner_stopped(stopped_first):
  cid = f"drain-starting-{uuid.uuid4().hex[:8]}"
  _starting_turn(cid)

  async def scenario():
    if stopped_first:
      await chat_mod.stop_chat_for(cid)
    await chat_mod.drain_all_for_restart(restart_nonce="restart-nonce-drain")
    if not stopped_first:
      await chat_mod.stop_chat_for(cid)

  asyncio.run(scenario())
  run = _run(cid)
  assert (run["status"], run["restart_nonce"]) == ("stopped", None)


@pytest.mark.parametrize("fenced_before_the_stop", [True, False])
def test_a_drain_during_a_stop_never_continues_the_starting_turn(
  monkeypatch, fenced_before_the_stop,
):
  """The process can end after the drain, before the Stop closes the run."""
  cid = f"drain-starting-{uuid.uuid4().hex[:8]}"
  _starting_turn(cid)

  async def drain_then_die(*_args, **_kwargs):
    await chat_mod.drain_all_for_restart(restart_nonce="restart-nonce-drain")
    raise RuntimeError("the process ended")

  monkeypatch.setattr(chat_mod, "_finish_run_strict", drain_then_die)

  async def scenario():
    if fenced_before_the_stop:
      await chat_mod.prepare_restart_intents("restart-nonce-drain")
    await chat_mod.stop_chat_for(cid)
    # A stamp after the failed Stop must not bring the turn back either.
    await chat_mod.prepare_restart_intents("restart-nonce-drain")

  asyncio.run(scenario())
  run = _run(cid)
  assert (run["status"], run["restart_nonce"]) == ("running", None)


def test_drain_interrupts_live_providers_concurrently(monkeypatch):
  """One slow provider must not consume every later chat's stop window."""
  ids = [
    "drain-parallel-a",
    "drain-parallel-b",
    "drain-parallel-c",
  ]
  handles = {}
  for cid in ids:
    _, _sink, handle = _live_turn(cid)
    handles[cid] = handle
  entered = set()
  all_entered = asyncio.Event()
  completed = set()

  for cid, handle in handles.items():
    async def _stop(timeout=2.0, *, _cid=cid, _handle=handle):
      del timeout
      entered.add(_cid)
      if len(entered) == len(ids):
        all_entered.set()
      await asyncio.wait_for(all_entered.wait(), timeout=0.5)
      registry.unregister(_cid, _handle.kind)
      completed.add(_cid)
      return True

    monkeypatch.setattr(handle, "stop", _stop)

  _run_drain()
  assert completed == set(ids)
  assert all(_run(cid)["status"] == "parked" for cid in ids)


def test_drain_terminal_snapshot_failure_keeps_authenticated_restart_intent(
  monkeypatch,
):
  """Transcript serialization failure no longer downgrades to manual."""
  cid = "drain-finalize-failure"
  _, sink, _ = _live_turn(cid)

  async def _fail_finalize():
    raise TypeError("Object is not JSON serializable")

  monkeypatch.setattr(sink, "finalize", _fail_finalize)
  assert _run_drain() == [{
    "chat_id": cid,
    "run_token": f"rt-{cid}",
  }]
  _drain_writer()

  assert _chat(cid)["running_status"] == "running"
  run = _run(cid)
  assert run["status"] == "running"
  assert run["restart_nonce"] == "restart-nonce-drain"


def test_drain_without_exact_run_token_stays_manual():
  cid = "drain-no-token"
  _seed(cid)
  bc = create_broadcast(cid)
  sink = chat_mod._ChatEventSink(bc, cid, run_token=None)
  chat_mod.register_active_sink(cid, sink)
  handle = _Handle(cid)
  registry.register(handle)

  assert _run_drain() == []
  _drain_writer()

  assert _chat(cid)["running_status"] == "running"
  assert _run(cid)["status"] == "running"


def test_authenticated_restart_fallback_becomes_due_park():
  cid = "reco-authenticated-restart"
  nonce = "restart-nonce-authorized"
  _seed(cid, messages=[
    {"role": "user", "content": "do work", "ts": 1},
    {"role": "assistant", "content": "partial", "ts": 2, "blocks": [
      {"type": "text", "content": "partial"},
      {"type": "error", "message": chat_mod.PAUSED_FOR_RESTART_MESSAGE},
    ]},
  ])
  db = SessionLocal()
  try:
    run = db.query(models.ChatRun).filter(
      models.ChatRun.id == f"rt-{cid}",
    ).one()
    run.restart_nonce = nonce
    db.commit()
    result = chat_mod.reconcile_startup_chats(
      db, restart_authorization=nonce,
    )
  finally:
    db.close()

  assert result.manual == []
  assert result.restart_parks == [cid]
  assert result.restart_waiting == []
  assert _chat(cid)["running_status"] is None
  run = _run(cid)
  assert run["status"] == "parked"
  assert run["park_reason"] == "restart"
  assert run["parked_until"] is not None
  assert run["restart_nonce"] == nonce
  errors = [
    block for block in _chat(cid)["messages"][-1]["blocks"]
    if block.get("type") == "error"
  ]
  assert len(errors) == 1
  assert errors[0]["resumable"] is True


@pytest.mark.parametrize("failure", ["finalize", "park"])
def test_delegated_restart_failure_recovers_with_exact_app_identity(
  failure, monkeypatch,
):
  """A failed drain still restores the accepted delegated execution."""
  cid = f"reco-delegated-{failure}-failure"
  nonce = "restart-nonce-drain"
  _, sink, _, app_id = _delegated_live_turn(cid)

  if failure == "finalize":
    async def _fail_finalize():
      raise TypeError("terminal snapshot unavailable")

    monkeypatch.setattr(sink, "finalize", _fail_finalize)
  else:
    async def _fail_park(*args, **kwargs):
      del args, kwargs
      raise RuntimeError("writer unavailable")

    monkeypatch.setattr(chat_mod, "_park_run_strict", _fail_park)

  assert _run_drain() == [{
    "chat_id": cid,
    "run_token": f"rt-{cid}",
  }]
  _drain_writer()
  assert _run(cid)["status"] == "running"

  # Simulate the new process: only the durable Delegation + exact restart
  # nonce survive. The generic app-work fallback would leave this manual.
  registry.reset_for_tests()
  chat_mod.unregister_active_sink(cid, sink)
  chat_mod._park_handoffs.clear()
  chat_mod.draining = False
  with SessionLocal() as db:
    result = chat_mod.reconcile_startup_chats(
      db, restart_authorization=nonce,
    )

  assert result.manual == []
  assert result.restart_parks == [cid]
  with SessionLocal() as db:
    recovered = db.get(models.ChatRun, f"rt-{cid}")
    assert recovered.status == "parked"
    assert recovered.park_reason == "restart"
    assert recovered.restart_nonce == nonce
    assert recovered.initiated_by_app_id == app_id


def test_authenticated_restart_fallback_keeps_generic_app_work_manual():
  """A restart nonce alone does not authorize an arbitrary app turn."""
  cid = "reco-generic-app-restart"
  nonce = "restart-nonce-generic-app"
  _seed(cid)
  with SessionLocal() as db:
    app = models.App(
      slug="restart-generic-app",
      source_dir="/tmp/mobius-tests/restart-generic-app",
      name="Generic app",
      description="",
      jsx_source="",
    )
    db.add(app)
    db.flush()
    chat = db.get(models.Chat, cid)
    chat.created_by_app_id = app.id
    run = db.get(models.ChatRun, f"rt-{cid}")
    run.initiated_by_app_id = app.id
    run.restart_nonce = nonce
    db.commit()
    result = chat_mod.reconcile_startup_chats(
      db, restart_authorization=nonce,
    )

  assert result.manual == [cid]
  assert result.restart_parks == []
  assert _run(cid)["status"] == "interrupted"


def test_delegated_restart_fallback_does_not_absorb_queued_app_work():
  """A valid Delegation restores only its turn, never later app work."""
  cid = "reco-delegated-app-work"
  nonce = "restart-nonce-app-work"
  queued = [{
    "role": "user",
    "content": "new unattended app task",
    "ts": 2,
    "_initiated_by_app_id": 1,
  }]
  _, sink, _, app_id = _delegated_live_turn(cid, pending=queued)
  with SessionLocal() as db:
    pending = list(db.get(models.Chat, cid).pending_messages or [])
    pending[0]["_initiated_by_app_id"] = app_id
    db.get(models.Chat, cid).pending_messages = pending
    db.get(models.ChatRun, f"rt-{cid}").restart_nonce = nonce
    db.commit()

  registry.reset_for_tests()
  chat_mod.unregister_active_sink(cid, sink)
  with SessionLocal() as db:
    result = chat_mod.reconcile_startup_chats(
      db, restart_authorization=nonce,
    )

  assert result.manual == [cid]
  assert result.restart_parks == []
  assert _chat(cid)["pending"] == [{
    "role": "user",
    "content": "new unattended app task",
    "ts": 2,
    "_initiated_by_app_id": app_id,
  }]


def test_unacknowledged_restart_intent_remains_manual():
  cid = "reco-unacknowledged-restart"
  _seed(cid)
  db = SessionLocal()
  try:
    run = db.query(models.ChatRun).filter(
      models.ChatRun.id == f"rt-{cid}",
    ).one()
    run.restart_nonce = "restart-nonce-unaccepted"
    db.commit()
    result = chat_mod.reconcile_startup_chats(
      db, restart_authorization="different-authorized-nonce",
    )
  finally:
    db.close()

  assert result.manual == [cid]
  assert result.restart_parks == []
  assert result.restart_waiting == []
  run = _run(cid)
  assert run["status"] == "interrupted"
  assert run["restart_nonce"] is None


def test_five_chat_restart_recovers_timeouts_and_finalize_failure(
  monkeypatch,
):
  """Regression for the production incident: all five opted turns resume."""
  nonce = "restart-nonce-five-chat"
  clean_id = "restart-five-clean"
  timeout_ids = [
    "restart-five-timeout-a",
    "restart-five-timeout-b",
    "restart-five-timeout-c",
  ]
  finalize_id = "restart-five-finalize"
  all_ids = [clean_id, *timeout_ids, finalize_id]
  sinks = {}
  handles = {}
  for cid in all_ids:
    _, sink, handle = _live_turn(cid)
    sinks[cid] = sink
    handles[cid] = handle
  for cid in timeout_ids:
    handles[cid]._stops = False

  async def _fail_finalize():
    raise TypeError("legacy path is not JSON serializable")

  monkeypatch.setattr(sinks[finalize_id], "finalize", _fail_finalize)

  covered = asyncio.run(chat_mod.drain_all_for_restart(
    restart_nonce=nonce,
  ))
  assert {item["chat_id"] for item in covered} == set(all_ids)
  assert _run(clean_id)["status"] == "parked"
  for cid in [*timeout_ids, finalize_id]:
    run = _run(cid)
    assert run["status"] == "running"
    assert run["restart_nonce"] == nonce

  # Simulate the new process: no old registry/sink survives the boot.
  registry.reset_for_tests()
  for cid, sink in sinks.items():
    chat_mod.unregister_active_sink(cid, sink)
  chat_mod._park_handoffs.clear()
  chat_mod.draining = False

  db = SessionLocal()
  try:
    result = chat_mod.reconcile_startup_chats(
      db, restart_authorization=nonce,
    )
  finally:
    db.close()
  assert set(result.restart_parks) == {*timeout_ids, finalize_id}
  assert result.manual == []
  assert result.restart_waiting == []
  assert all(_run(cid)["status"] == "parked" for cid in all_ids)

  scheduled = []

  async def _record_resume(
    chat_id, park_token=None, *, restart_authorization=None,
  ):
    scheduled.append((chat_id, park_token, restart_authorization))
    return True

  monkeypatch.setattr(chat_mod, "_auto_resume_chat", _record_resume)
  db = SessionLocal()
  try:
    sweep = asyncio.run(chat_mod.sweep_reset_parks(
      db, restart_authorization=nonce,
    ))
  finally:
    db.close()

  assert len(sweep.resolved) == chat_mod.RESTART_AUTO_RESUME_BATCH_SIZE
  assert sweep.restart_deferred is True
  assert {item[0] for item in scheduled} == set(sweep.resolved)
  assert all(item[2] == nonce for item in scheduled)


# -- (c) boot reconcile marks the note resumable (no double note) + notify once


def test_reconcile_marks_paused_note_resumable_without_double_note():
  cid = "reco-drained"
  _seed(cid, messages=[
    {"role": "user", "content": "hi", "ts": 1},
    {"role": "assistant", "ts": 2, "content": "partial", "blocks": [
      {"type": "text", "content": "partial"},
      {"type": "error", "message": chat_mod.PAUSED_FOR_RESTART_MESSAGE},
    ]},
  ])

  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()

  assert cid in reconciled
  state = _chat(cid)
  assert state["running_status"] is None
  assert _run(cid)["status"] == "interrupted"
  blocks = state["messages"][-1]["blocks"]
  errors = [b for b in blocks if b.get("type") == "error"]
  # Exactly ONE error note (no second interrupted note stacked on the drain's),
  # and it is now resumable.
  assert len(errors) == 1
  assert errors[0]["message"] == chat_mod.PAUSED_FOR_RESTART_MESSAGE
  assert errors[0]["resumable"] is True
  # The upgrade also stamps the benign pause descriptor so a drain note
  # persisted before it existed (or whose live event never landed) renders
  # in the calm "Paused" family, not danger-red.
  assert errors[0]["pause"] == {"kind": "restart", "manual": True}


def test_reconcile_crash_note_is_resumable():
  cid = "reco-crash"
  # No assistant content — a crash mid-turn before anything streamed.
  _seed(cid, messages=[{"role": "user", "content": "hi", "ts": 1}])

  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()

  assert cid in reconciled
  assert _run(cid)["status"] == "interrupted"
  blocks = _chat(cid)["messages"][-1]["blocks"]
  note = next(b for b in blocks if b.get("type") == "error")
  assert note["resumable"] is True


def test_reconcile_question_tail_note_is_not_resumable():
  """When the interrupted turn ends on an unanswered question, the question
  card is the tail affordance — answering it resumes the turn. The inserted
  wait-note must NOT carry resumable, or a Resume button would compete with
  the card and send a visible 'continue' instead of the answer."""
  cid = "reco-question"
  _seed(cid, messages=[
    {"role": "user", "content": "hi", "ts": 1},
    {"role": "assistant", "ts": 2, "content": "", "blocks": [
      {"type": "text", "content": "thinking"},
      {"type": "question", "id": "q1", "text": "Which one?"},
    ]},
  ])

  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()

  assert cid in reconciled
  blocks = _chat(cid)["messages"][-1]["blocks"]
  # The question stays the tail block, and the inserted note is inert.
  assert blocks[-1].get("type") == "question"
  note = next(b for b in blocks if b.get("type") == "error")
  assert "answer is still needed" in note["message"]
  assert not note.get("resumable")


def test_authenticated_restart_question_stays_waiting_not_manual():
  """An exact restart must preserve a question without claiming it failed.

  The owner still has to answer the card; neither automatic Continue nor the
  generic "tap to resume" crash notification is a valid continuation.
  """
  cid = "reco-authenticated-question"
  nonce = "restart-nonce-question"
  _seed(cid, messages=[
    {"role": "user", "content": "hi", "ts": 1},
    {
      "id": f"rt-{cid}",
      "role": "assistant", "ts": 2, "content": "", "blocks": [
      {"type": "text", "content": "I need your approval."},
      {
        "type": "question",
        "question_id": "q1",
        "questions": [{"id": "q1", "question": "Restart now?"}],
      },
    ]},
  ])
  db = SessionLocal()
  try:
    run = db.query(models.ChatRun).filter(
      models.ChatRun.id == f"rt-{cid}",
    ).one()
    chat = db.query(models.Chat).filter(models.Chat.id == cid).one()
    run.restart_nonce = nonce
    chat.pending_question_id = "q1"
    db.commit()
    result = chat_mod.reconcile_startup_chats(
      db, restart_authorization=nonce,
    )
  finally:
    db.close()

  assert result.manual == []
  assert result.restart_parks == []
  assert result.restart_waiting == [cid]
  run = _run(cid)
  assert run["status"] == "interrupted"
  assert run["restart_nonce"] is None
  chat = _chat(cid)
  blocks = chat["messages"][-1]["blocks"]
  assert blocks[-1]["type"] == "question"
  note = next(block for block in blocks if block["type"] == "error")
  assert "answer is still needed" in note["message"]
  assert not note.get("resumable")
  assert chat["pending_question_id"] == "q1"
  assert chat["active_assistant_message_id"] == f"rt-{cid}"


def test_reconcile_restart_note_normalizes_before_open_question():
  """A fallback marker may contain either historical block ordering."""
  cid = "reco-restart-question-order"
  _seed(cid, messages=[
    {"role": "user", "content": "hi", "ts": 1},
    {"role": "assistant", "ts": 2, "content": "", "blocks": [
      {"type": "text", "content": "thinking"},
      {"type": "question", "questions": [{"question": "Which one?"}]},
      {
        "type": "error",
        "message": chat_mod.PAUSED_FOR_RESTART_MESSAGE,
        "resumable": True,
        "pause": {"kind": "restart"},
      },
    ]},
  ])

  db = SessionLocal()
  try:
    assert chat_mod.reconcile_interrupted_chats(db) == [cid]
  finally:
    db.close()

  blocks = _chat(cid)["messages"][-1]["blocks"]
  assert [block["type"] for block in blocks] == [
    "text", "error", "question",
  ]
  assert not blocks[1].get("resumable")
  assert blocks[1]["pause"] == {"kind": "restart", "manual": True}


def test_historical_restart_note_does_not_mask_a_newer_crash():
  cid = "reco-historical-restart-note"
  _seed(cid, messages=[
    {"role": "user", "content": "hi", "ts": 1},
    {"role": "assistant", "ts": 2, "content": "new work", "blocks": [
      {"type": "error", "message": chat_mod.PAUSED_FOR_RESTART_MESSAGE},
      {"type": "text", "content": "new work after recovery"},
    ]},
  ])

  db = SessionLocal()
  try:
    assert chat_mod.reconcile_interrupted_chats(db) == [cid]
  finally:
    db.close()

  blocks = _chat(cid)["messages"][-1]["blocks"]
  errors = [block for block in blocks if block.get("type") == "error"]
  assert len(errors) == 2
  assert errors[-1]["message"] != chat_mod.PAUSED_FOR_RESTART_MESSAGE
  assert errors[-1]["resumable"] is True


def test_notify_after_reconcile_fires_once(owner_token, monkeypatch):
  del owner_token  # fixture creates the owner row notify_after_reconcile needs
  calls = []
  monkeypatch.setattr(
    "app.push.notify_owner",
    lambda db, owner_id, **kw: calls.append(kw) or "notif-id",
  )

  db = SessionLocal()
  try:
    result = chat_mod.notify_after_reconcile(db, ["c1", "c2", "c3"])
  finally:
    db.close()

  assert result == "notif-id"
  assert len(calls) == 1
  assert "resume" in calls[0]["body"].lower()


def test_notify_after_reconcile_noop_when_nothing_reconciled(owner_token, monkeypatch):
  del owner_token
  calls = []
  monkeypatch.setattr(
    "app.push.notify_owner",
    lambda db, owner_id, **kw: calls.append(kw) or "notif-id",
  )

  db = SessionLocal()
  try:
    assert chat_mod.notify_after_reconcile(db, []) is None
  finally:
    db.close()
  assert calls == []


# -- (d) a send while draining queues instead of starting ---------------------

def test_send_while_draining_queues_instead_of_starting(client, auth):
  cid = str(uuid.uuid4())
  db = SessionLocal()
  try:
    db.add(create_chat(
      id=cid,
      title="t",
      messages=[],
      agent_settings_json={"model": "claude-opus-4-8"},
    ))
    db.commit()
  finally:
    db.close()

  chat_mod.draining = True
  try:
    r = client.post(
      f"/api/chats/{cid}/messages",
      headers=auth,
      json={"content": "hello while draining"},
    )
  finally:
    chat_mod.draining = False

  assert r.status_code == 202
  assert r.json()["status"] == "queued"
  # No turn was started; the send sits in the durable queue for post-restart.
  assert not chat_mod.is_chat_running(cid)
  assert len(_chat(cid)["pending"]) == 1


def test_force_steer_while_draining_queues_too(client, auth):
  """force_steer must not pierce the drain gate: a steer accepted while the
  drain is interrupting a handle can buffer into the dying runner's
  continuation (or, with no running turn, fall through to a fresh StartTurn).
  During the restart window every send queues — steer included."""
  cid = str(uuid.uuid4())
  db = SessionLocal()
  try:
    db.add(create_chat(
      id=cid,
      title="t",
      messages=[],
      agent_settings_json={"model": "claude-opus-4-8"},
    ))
    db.commit()
  finally:
    db.close()

  chat_mod.draining = True
  try:
    r = client.post(
      f"/api/chats/{cid}/messages",
      headers=auth,
      json={"content": "steer while draining", "force_steer": True},
    )
  finally:
    chat_mod.draining = False

  assert r.status_code == 202
  assert r.json()["status"] == "queued"
  assert not chat_mod.is_chat_running(cid)
  assert len(_chat(cid)["pending"]) == 1


def test_stop_during_drain_preserves_pending():
  """A Stop landing inside the drain window keeps the queue: holding deletes
  nothing and nothing is resent, so the queued text survives the restart and
  waits for the owner's next send."""
  queued = [{"role": "user", "content": "queued", "ts": 2, "_owner_input_at": "2026-11-06T10:00:00+00:00"}]
  _live_turn("stop-in-drain", pending=list(queued))

  chat_mod.draining = True
  try:
    db = SessionLocal()
    try:
      asyncio.run(chat_mod.stop_chat_for("stop-in-drain", db=db))
    finally:
      db.close()
  finally:
    chat_mod.draining = False
  _drain_writer()

  assert _chat("stop-in-drain")["pending"] == [{**queued[0], "held": True}]


def test_wedged_sweep_stands_down_while_draining():
  """The wedged-marker sweep must not clear a marker the drain deliberately
  left set (design §2.3 — the sweeps stand down during a drain)."""
  _seed("sweep-drain")
  chat_mod.draining = True
  try:
    db = SessionLocal()
    try:
      swept = asyncio.run(chat_mod.sweep_wedged_runs(db))
    finally:
      db.close()
  finally:
    chat_mod.draining = False
  assert swept == []
  assert _chat("sweep-drain")["running_status"] == "running"


@pytest.mark.parametrize("recovery", ["manual", "automatic"])
def test_restart_continues_a_then_normal_completion_delivers_queued_b(
  client, auth, monkeypatch, recovery,
):
  """The real drain, recovery admission and terminal queue handoff agree."""
  from app.chat_queue import TerminalDisposition
  from app.chat_writer import PrepareAutoResume

  cid = f"recovery-order-{recovery}"
  interrupted = f"rt-{cid}"
  queued = {"role": "user", "content": "Answer B", "cid": "owner-b", "ts": 2}
  _live_turn(cid, pending=[queued], partial="Answer A is partly written")
  with SessionLocal() as db:
    db.get(models.Chat, cid).agent_settings_json = {"model": "claude-opus-4-8"}
    db.commit()
  original_generation = chat_mod.current_run_generation(cid)
  assert _run_drain() == [{"chat_id": cid, "run_token": interrupted}]
  assert _chat(cid)["pending"] == [queued]

  # A late terminal from the physically interrupted attempt must not admit B.
  with SessionLocal() as db:
    outcome = asyncio.run(chat_mod._drain_and_release(
      db, cid, original_generation, "must-not-start-b",
      ending_run_token=interrupted, ending_status="failed",
    ))
  assert outcome[-1] is TerminalDisposition.STALE_NO_ACTION
  assert _chat(cid)["pending"] == [queued]

  # Simulate process-local boot state; the durable park/queue are untouched.
  chat_mod.draining = False
  chat_mod._park_handoffs.pop(cid, None)
  chat_mod.forget_chat(cid)
  registry._admission_closed = False
  from app.broadcast import remove_broadcast
  remove_broadcast(cid)
  started = []

  async def capture(messages, **kwargs):
    started.append({"messages": messages, **kwargs})

  monkeypatch.setattr("app.routes.chats_stream.run_chat", capture)
  monkeypatch.setattr(chat_mod, "run_chat", capture)

  if recovery == "manual":
    response = client.post(f"/api/chats/{cid}/messages", headers=auth, json={
      "content": "continue", "continuation": "manual", "cid": "resume-a",
      "resume_run_id": interrupted,
    })
    assert response.status_code == 202, response.text
  else:
    get_writer().submit(PrepareAutoResume(
      chat_id=cid, run_token=interrupted,
    )).result(timeout=5)
    monkeypatch.setattr("app.restart_ledger.authorized_restart_nonce", lambda: "restart-nonce-drain")

    async def resume():
      result = await chat_mod._auto_resume_chat(cid, park_token=interrupted)
      await asyncio.sleep(0)
      return result

    assert asyncio.run(resume()) is True

  assert len(started) == 1
  expected_recovery_prompt = {
    "manual": "Resume the interrupted owner work from its saved state.",
    "automatic": (
      "Resume the interrupted owner work after the planned server restart."
    ),
  }[recovery]
  assert started[0]["messages"][-1].content == expected_recovery_prompt
  assert all(row.content != "Answer B" for row in started[0]["messages"])
  assert _chat(cid)["pending"] == [queued]
  resumed_token = started[0]["run_token"]
  with SessionLocal() as db:
    assert db.get(models.ChatRun, resumed_token).root_run_id == interrupted

  bc = create_broadcast(cid)
  sink = chat_mod._ChatEventSink(
    bc, cid, run_token=resumed_token,
  )
  sink.publish({"type": "text", "content": "Answer A finished"})

  async def finish_a():
    with SessionLocal() as db:
      result = await chat_mod._complete_turn(
        bc=bc, sink=sink, db=db, chat_id=cid,
        run_gen=chat_mod.current_run_generation(cid), provider_id="claude",
        cost_usd=0, close_browser=False,
      )
    await asyncio.sleep(0)
    return result

  assert asyncio.run(finish_a()) is TerminalDisposition.CONTINUATION_PROMOTED
  assert len(started) == 2
  assert started[-1]["messages"][-1].content == "Answer B"
  assert _chat(cid)["pending"] == []
  with SessionLocal() as db:
    assert db.get(models.ChatRun, resumed_token).status == "completed"
    assert db.get(models.ChatRun, started[-1]["run_token"]).root_run_id == started[-1]["run_token"]
  rows = _chat(cid)["messages"]
  a_index = next(i for i, row in enumerate(rows) if any(
    block.get("content") == "Answer A finished" for block in row.get("blocks", [])
  ))
  b_index = next(i for i, row in enumerate(rows) if row.get("cid") == "owner-b")
  assert a_index < b_index


def test_drain_lets_a_finished_turns_claude_process_finish_closing():
  """A turn that ended just before the restart flushes its session first."""
  from app import claude_sdk_runner

  closed: list[str] = []

  async def drain_with_one_closing_process():
    async def closing():
      await asyncio.sleep(0.05)
      closed.append("session flushed")

    claude_sdk_runner._release_in_background(
      "finished-before-restart", {"finished-session"}, closing(),
    )
    await chat_mod.drain_all_for_restart(restart_nonce="release-join")
    return list(closed)

  try:
    assert asyncio.run(drain_with_one_closing_process()) == ["session flushed"]
  finally:
    chat_mod.draining = False


# -- a stop the host asks for (machine reboot, docker restart) -----------------

@pytest.fixture
def host_stop(monkeypatch, tmp_path):
  """Deliver a host's SIGTERM to a loop, with uvicorn's handler stubbed."""
  import signal
  from types import SimpleNamespace

  from app import restart_ledger, restart_util

  served_stops = []
  monkeypatch.setattr(restart_util, "_host_stop_pause", None)
  monkeypatch.setattr(
    restart_ledger, "get_settings", lambda: SimpleNamespace(data_dir=str(tmp_path)),
  )
  previous = signal.signal(signal.SIGTERM, lambda *_args: served_stops.append(1))

  async def stop(after_signal=None):
    import os
    restart_util.pause_chats_on_host_stop()
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.sleep(0)
    if after_signal is not None:
      await after_signal()
    await asyncio.sleep(0.05)
    await restart_util.finish_host_stop_pause()

  yield SimpleNamespace(
    stop=stop, served_stops=served_stops,
    intent=tmp_path / ".restart-continuation-intent.json",
  )
  signal.signal(signal.SIGTERM, previous)


def test_host_stop_pauses_live_chats_to_continue_after_the_next_boot(host_stop):
  import json

  cid = f"host-stop-{uuid.uuid4().hex[:8]}"
  _live_turn(cid)
  asyncio.run(host_stop.stop())

  assert host_stop.served_stops == [1], "the server must still stop"
  nonce = json.loads(host_stop.intent.read_text())["nonce"]
  run = _run(cid)
  assert (run["status"], run["park_reason"], run["restart_nonce"]) == (
    "parked", "restart", nonce,
  )
  blocks = _chat(cid)["messages"][-1]["blocks"]
  assert [b.get("message") or b.get("content") for b in blocks] == [
    "partial answer", chat_mod.PAUSED_FOR_HOST_STOP_MESSAGE,
  ]


def test_host_stop_stamps_a_turn_whose_provider_cannot_stop_in_time(host_stop):
  # The five seconds before SIGKILL may not suffice; the stamp alone must let
  # the next boot continue the chat.
  import json

  cid = f"host-stop-{uuid.uuid4().hex[:8]}"
  _bc, _sink, handle = _live_turn(cid)
  handle._stops = False
  asyncio.run(host_stop.stop())

  run = _run(cid)
  assert run["status"] == "running"
  assert run["restart_nonce"] == json.loads(host_stop.intent.read_text())["nonce"]


def test_host_stop_continues_a_turn_only_the_second_stamp_finds(
  host_stop, monkeypatch,
):
  import json

  cid = f"host-stop-{uuid.uuid4().hex[:8]}"
  assert registry.mark_starting(cid)
  interrupt = chat_mod._interrupt_and_park_live_turns

  async def commit_the_run_meanwhile(*args, **kwargs):
    # Let the first stamp commit before the turn's own run does.
    await asyncio.sleep(0.02)
    _seed(cid)
    return await interrupt(*args, **kwargs)

  monkeypatch.setattr(
    chat_mod, "_interrupt_and_park_live_turns", commit_the_run_meanwhile,
  )
  asyncio.run(host_stop.stop())

  nonce = json.loads(host_stop.intent.read_text())["nonce"]
  assert _run(cid)["restart_nonce"] == nonce


def test_planned_restart_is_not_paused_a_second_time_by_its_own_sigterm(host_stop):
  cid = f"host-stop-{uuid.uuid4().hex[:8]}"
  _live_turn(cid)

  async def planned():
    await chat_mod.drain_all_for_restart(restart_nonce="planned-nonce")
    await host_stop.stop()

  asyncio.run(planned())
  assert host_stop.served_stops == [1]
  assert not host_stop.intent.exists()
  assert _run(cid)["restart_nonce"] == "planned-nonce"


@pytest.mark.parametrize("stopped_first", [True, False])
def test_host_stop_never_continues_a_turn_the_owner_stopped(host_stop, stopped_first):
  # The provider outlives the server's stop limit, so nothing settles the run.
  cid = f"host-stop-{uuid.uuid4().hex[:8]}"
  _bc, _sink, handle = _live_turn(cid)
  handle._stops = False

  async def scenario():
    if stopped_first:
      await chat_mod.stop_chat_for(cid)
      await host_stop.stop()
    else:
      await host_stop.stop(after_signal=lambda: chat_mod.stop_chat_for(cid))

  asyncio.run(scenario())
  run = _run(cid)
  assert run["status"] in {"running", "stopped"}
  assert run["restart_nonce"] is None


def test_host_stop_without_live_chats_requests_no_continuation(host_stop):
  # Otherwise it would start the repeat guard and leave the next stop manual.
  asyncio.run(host_stop.stop())
  assert host_stop.served_stops == [1]
  assert not host_stop.intent.exists()
