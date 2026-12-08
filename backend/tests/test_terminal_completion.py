"""Terminal-completion state-machine tests (design 2026-06-01, §F).

Every test here drives the REAL `run_chat` wrapper (never `_complete_turn`
directly) so it covers `run_chat`'s `finally` + the locked terminal
transition together — the layer where the marker-clear decision now lives.
Tests 3 and 4 use DETERMINISTIC SMALL-TIMEOUT SEAMS (monkeypatching the
module constants small) so the bound trips without waiting 65 real seconds.
Test 3 and the failure-half of test 8 use a reconcile-after-restart
simulation (the `reconcile_interrupted_chats` pure function, exactly as
`test_crash_recovery.py` does) to prove the marker left set is recoverable.

The conftest `fresh_db` fixture starts a real writer actor per test bound to
the test DB, so `get_writer()` is the real path throughout.
"""
from app import transcript_rows
from app.chat_writer import create_chat

import asyncio
import importlib
import json
import os
import pathlib
import threading
import time

import pytest

from app import chat as chat_mod
from app import browser_profiles, chat_queue, chat_writer, models
from app.broadcast import ChatBroadcast, create_broadcast
from app.chat_transcript import materialized_messages
from app.chat_writer import Barrier, get_writer
from app.database import SessionLocal
from app.deps import Principal


# -- shared harness ------------------------------------------------------
def _drain_actor():
  get_writer().submit(Barrier()).result(timeout=5)


def _seed_owner_and_creds():
  """Seed an Owner + a Claude creds file so `run_chat` reaches the SDK
  branch instead of bailing at the no-owner / auth-error guard."""
  from app import auth as auth_mod

  db = SessionLocal()
  try:
    if db.query(models.Owner).first() is None:
      db.add(models.Owner(
        username="o", hashed_password=auth_mod.hash_password("x"),
        provider="claude",
      ))
      db.commit()
  finally:
    db.close()
  creds = (
    pathlib.Path(os.environ["DATA_DIR"]) / "cli-auth" / "claude"
    / ".credentials.json"
  )
  creds.parent.mkdir(parents=True, exist_ok=True)
  creds.write_text(json.dumps({
    "claudeAiOauth": {
      "accessToken": "test-token",
      "expiresAt": int(time.time() * 1000) + 3_600_000,
    },
  }), encoding="utf-8")


def _seed_chat(chat_id, messages=None, pending=None, running=None,
               session_id="sess", run_token=None):
  from datetime import UTC, datetime

  db = SessionLocal()
  try:
    chat = create_chat(
      id=chat_id, title="t",
      messages=messages if messages is not None else [],
      pending_messages=pending if pending is not None else [],
      session_id=session_id, provider="claude",
      agent_settings_json={"model": "claude-sonnet-4-6"},
    )
    db.add(chat)
    if running:
      run_id = run_token or (
        f"rt-{chat_id[1:]}" if chat_id.startswith("t")
        else f"rt-{chat_id}"
      )
      db.add(models.ChatRun(
        id=run_id,
        chat_id=chat_id,
        status="running",
        provider="claude",
        started_at=datetime.now(UTC),
      ))
    db.commit()
  finally:
    db.close()
  return chat_id


def _load(chat_id):
  db = SessionLocal()
  try:
    chat = db.query(models.Chat).filter(models.Chat.id == chat_id).first()
    running = db.query(models.ChatRun.id).filter(
      models.ChatRun.chat_id == chat_id,
      models.ChatRun.status == "running",
    ).first() is not None
    return None if chat is None else {
      "messages": list(transcript_rows.history(chat)),
      "pending_messages": list(chat.pending_messages or []),
      "running": running,
    }
  finally:
    db.close()


def _seed_run(run_id, chat_id, *, provider="claude"):
  from datetime import UTC, datetime

  db = SessionLocal()
  try:
    run = db.query(models.ChatRun).filter(models.ChatRun.id == run_id).first()
    if run is None:
      db.query(models.ChatRun).filter(
        models.ChatRun.chat_id == chat_id,
        models.ChatRun.status == "running",
      ).delete(synchronize_session=False)
      run = models.ChatRun(
        id=run_id,
        chat_id=chat_id,
        started_at=datetime.now(UTC),
      )
      db.add(run)
    run.status = "running"
    run.provider = provider
    db.commit()
  finally:
    db.close()


def _run_outcomes(chat_id):
  db = SessionLocal()
  try:
    return {
      row.id: row.status
      for row in db.query(models.ChatRun).filter(
        models.ChatRun.chat_id == chat_id,
      ).all()
    }
  finally:
    db.close()


def _run_metrics(run_id):
  db = SessionLocal()
  try:
    run = db.query(models.ChatRun).filter(models.ChatRun.id == run_id).one()
    return {
      "cost_usd": run.cost_usd,
      "input_tokens": run.input_tokens,
      "output_tokens": run.output_tokens,
      "total_tokens": run.total_tokens,
      "usage_json": run.usage_json,
    }
  finally:
    db.close()


def _run_real_chat(chat_id, *, run_token, run_gen, provider_id="claude",
                   published=None):
  """Drive the REAL run_chat for `chat_id` (Claude branch) on a fresh
  broadcast, capturing published event types into `published` if given."""
  bc = create_broadcast(chat_id)
  if published is not None:
    orig = bc.publish
    bc.publish = lambda e: (published.append(e.get("type")), orig(e))[1]
  asyncio.run(
    chat_mod.run_chat(
      [chat_mod.schemas.ChatMessage(role="user", content="hi")],
      chat_id=chat_id, session_id="sess", provider_id=provider_id,
      run_gen=run_gen, run_token=run_token,
    )
  )


def _patch_claude_runner(monkeypatch, *, text="partial answer"):
  """Make the Claude SDK runner stream one text block (so finalize() has
  blocks to commit) then return a clean result."""
  async def fake_runner(*, bc, **kwargs):
    if text is not None:
      bc.publish({"type": "text", "text_item_id": "reply", "content": text})
      bc.publish({"type": "text_final", "text_item_id": "reply", "content": text})
    return {"session_id": "sess", "cost_usd": 0.0}

  import app.claude_sdk_runner as csr
  monkeypatch.setattr(csr, "run_claude_sdk_turn", fake_runner)


def _seed_provider_turn(monkeypatch, provider_id, cid, token):
  _seed_owner_and_creds()
  _seed_chat(cid, messages=[{"role": "user", "content": "hi", "ts": 1}],
             running="running", run_token=token)
  with SessionLocal() as db:
    row = db.get(models.Chat, cid)
    row.provider = provider_id
    row.agent_settings_json = {
      "model": "claude-sonnet-4-6" if provider_id == "claude" else "gpt-5.4",
    }
    db.commit()
  # Provider objects are process singletons. Patch their class, not a bound
  # instance method: restoring an instance override would shadow later tests'
  # class patches after this test's teardown.
  provider_type = type(chat_mod.registered_provider(provider_id))
  monkeypatch.setattr(provider_type, "check_auth", lambda self, _data_dir: None)

  async def ready(self, _data_dir):
    pass

  monkeypatch.setattr(provider_type, "ensure_auth", ready)


@pytest.mark.parametrize("provider_id", ["claude", "codex"])
def test_provider_launch_uses_shared_browser_profile(monkeypatch, tmp_path, provider_id):
  cid, token = "shared-browser-profile", "rt-shared-browser-profile"
  _seed_provider_turn(monkeypatch, provider_id, cid, token)
  profile = tmp_path / "alternate-profile"
  monkeypatch.setattr(browser_profiles, "chat_browser_profile_path", lambda chat_id: profile)
  profiles = []

  async def runner(**kwargs):
    profiles.append(kwargs["base_env"]["AGENT_BROWSER_PROFILE"])
    return {"cost_usd": 0.0}

  monkeypatch.setattr(
    importlib.import_module(f"app.{provider_id}_sdk_runner"),
    f"run_{provider_id}_sdk_turn", runner,
  )
  chat_mod.mark_starting(cid)
  _run_real_chat(cid, run_token=token, provider_id=provider_id,
                 run_gen=chat_mod.current_run_generation(cid))
  assert profiles == [str(profile)]


@pytest.mark.parametrize("provider_id", ["claude", "codex"])
@pytest.mark.parametrize("ack_failure", [False, True])
def test_provider_entry_requires_durable_admission_ack(
  monkeypatch, provider_id, ack_failure,
):
  """An ack failure must not invoke either provider, even with zero output."""
  import importlib

  cid, token = "provider-admission", "rt-provider-admission"
  _seed_provider_turn(monkeypatch, provider_id, cid, token)
  entered = []

  async def runner(**_kwargs):
    with SessionLocal() as db:
      assert db.get(models.ChatRun, token).provider_execution_admitted is True
    entered.append(token)
    return {"cost_usd": 0.0}

  monkeypatch.setattr(
    importlib.import_module(f"app.{provider_id}_sdk_runner"),
    f"run_{provider_id}_sdk_turn", runner,
  )
  attempted = []
  admit = chat_writer.ChatWriterActor._admit_provider_execution

  def admission(self, db, cmd):
    attempted.append(cmd.run_token)
    if ack_failure:
      raise chat_writer._PersistFailed("admission commit failed")
    return admit(self, db, cmd)

  monkeypatch.setattr(chat_writer.ChatWriterActor, "_admit_provider_execution", admission)
  chat_mod.mark_starting(cid)
  _run_real_chat(cid, run_token=token,
                 run_gen=chat_mod.current_run_generation(cid), provider_id=provider_id)
  assert attempted == [token]
  assert entered == ([] if ack_failure else [token])


# -- 1. empty-queue final continuation CLEARS the marker -----------------
def test_empty_queue_terminal_clears_marker(monkeypatch):
  """A normal turn with an empty pending queue: the marker is cleared
  durably INSIDE the locked terminal transition, no queued_turn_starting is
  emitted, and the chat is forgotten only AFTER the clear (the generation
  counter is dropped via forget_chat once the marker is gone)."""
  _seed_owner_and_creds()
  _seed_chat(
    "t1", messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[], running="running",
  )
  _patch_claude_runner(monkeypatch)

  chat_mod.mark_starting("t1")
  gen = chat_mod.current_run_generation("t1")
  published = []
  _run_real_chat("t1", run_token="rt-1", run_gen=gen, published=published)
  _drain_actor()

  state = _load("t1")
  assert state["running"] is False, "empty-queue terminal must clear marker"
  assert "queued_turn_starting" not in published
  assert "done" in published
  # The chat was forgotten (generation dropped) after the clear.
  assert chat_mod.current_run_generation("t1") == 0
  assert not chat_mod.registry.is_alive("t1")


def test_settled_turn_reclaims_caches_off_the_event_loop(monkeypatch):
  """Removing routine summaries must not remove upstream terminal cleanup.

  The allocator trim and page-cache reclaim run in a worker; there is no
  explicit full collection, which held the GIL and froze the loop."""
  import gc
  from app import allocator, file_cache

  _seed_owner_and_creds()
  _seed_chat(
    "settled-reclaim",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[], running="running", run_token="rt-settled-reclaim",
  )
  _patch_claude_runner(monkeypatch)
  calls = []
  monkeypatch.setattr(gc, "collect", lambda *_gen: calls.append("gc"))

  def trim():
    try:
      asyncio.get_running_loop()
    except RuntimeError:
      calls.append("trim off loop")

  monkeypatch.setattr(allocator, "trim_glibc", trim)
  monkeypatch.setattr(
    file_cache, "reclaim_settled_cache",
    lambda data_dir, chat_id: calls.append((data_dir, chat_id)),
  )

  chat_mod.mark_starting("settled-reclaim")
  _run_real_chat(
    "settled-reclaim", run_token="rt-settled-reclaim",
    run_gen=chat_mod.current_run_generation("settled-reclaim"),
  )

  assert "gc" not in calls
  assert "trim off loop" in calls
  assert any(item[1] == "settled-reclaim" for item in calls if isinstance(item, tuple))


def test_provider_error_clears_marker_but_records_failed_run(monkeypatch):
  """The runner's terminal error is a settled turn, not a successful one.

  This is the production OAuth/capacity-error shape: the error is persisted in
  the transcript, the chat becomes idle, and the per-run observability row
  records ``failed`` rather than overloading ``completed`` as "any terminal".
  """
  _seed_owner_and_creds()
  _seed_chat(
    "t1-failed", messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[], running="running",
  )
  _seed_run("rt-1-failed", "t1-failed")

  async def error_runner(**_kwargs):
    return {
      "session_id": "sess",
      "cost_usd": 0.0,
      "error": "authentication failed",
    }

  import app.claude_sdk_runner as csr
  monkeypatch.setattr(csr, "run_claude_sdk_turn", error_runner)

  chat_mod.mark_starting("t1-failed")
  gen = chat_mod.current_run_generation("t1-failed")
  published = []
  _run_real_chat(
    "t1-failed",
    run_token="rt-1-failed",
    run_gen=gen,
    published=published,
  )
  _drain_actor()

  assert _load("t1-failed")["running"] is False
  assert _run_outcomes("t1-failed") == {"rt-1-failed": "failed"}
  assert "error" in published
  assert "done" in published


def test_provider_error_handoff_keeps_failed_predecessor(monkeypatch):
  """A queued continuation gets a fresh running row without laundering the
  provider-error predecessor into ``completed`` during PromotePending."""
  _seed_owner_and_creds()
  _seed_chat(
    "t1-failed-queued",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "next", "ts": 2}],
    running="running",
  )
  _seed_run("rt-1-failed-queued", "t1-failed-queued")

  async def error_runner(**_kwargs):
    return {"session_id": "sess", "cost_usd": 0.0, "error": "capacity"}

  import app.claude_sdk_runner as csr
  monkeypatch.setattr(csr, "run_claude_sdk_turn", error_runner)
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )

  chat_mod.mark_starting("t1-failed-queued")
  gen = chat_mod.current_run_generation("t1-failed-queued")
  _run_real_chat(
    "t1-failed-queued",
    run_token="rt-1-failed-queued",
    run_gen=gen,
  )
  _drain_actor()

  assert len(scheduled) == 1
  successor_token = scheduled[0]["run_token"]
  assert _run_outcomes("t1-failed-queued") == {
    "rt-1-failed-queued": "failed",
    successor_token: "running",
  }
  assert _load("t1-failed-queued")["running"] is True


@pytest.mark.parametrize("queued", [False, True], ids=["settled", "handoff"])
def test_empty_provider_result_persists_retryable_failure(monkeypatch, queued):
  """A clean-looking provider return with no renderable output is a failed
  run, including when queued work immediately opens a successor turn."""
  cid = f"t1-empty-{'queued' if queued else 'settled'}"
  run_token = f"rt-{cid}"
  pending = (
    [{"role": "user", "content": "next", "ts": 2}] if queued else []
  )
  _seed_owner_and_creds()
  _seed_chat(
    cid,
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=pending,
    running="running",
  )
  _seed_run(run_token, cid)
  _patch_claude_runner(monkeypatch, text=None)
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )

  chat_mod.mark_starting(cid)
  gen = chat_mod.current_run_generation(cid)
  _run_real_chat(cid, run_token=run_token, run_gen=gen)
  _drain_actor()

  state = _load(cid)
  retry_blocks = [
    block
    for message in state["messages"]
    if message.get("role") == "assistant"
    for block in message.get("blocks", [])
    if block.get("type") == "error"
  ]
  # `resumable` is the point of the marker, not incidental: it is what renders
  # the one-tap Resume button, so a lost reply is recoverable instead of a
  # dead-end notice. Pinned in the block shape so it cannot regress silently.
  assert retry_blocks == [{
    "type": "error",
    "message": "This turn ended without a response.",
    "resumable": True,
  }]
  outcomes = _run_outcomes(cid)
  assert outcomes[run_token] == "failed"
  if queued:
    assert len(scheduled) == 1
    assert outcomes[scheduled[0]["run_token"]] == "running"
    assert state["running"] is True
  else:
    assert scheduled == []
    assert outcomes == {run_token: "failed"}
    assert state["running"] is False


def test_a_reply_that_is_only_a_chat_note_block_is_not_a_lost_reply(monkeypatch):
  """The block is hidden from the transcript, but the agent did answer: the
  turn completes quietly instead of ending "without a response"."""
  from app.silent_chat_note import END, START
  cid = "t1-note-only"
  run_token = f"rt-{cid}"
  _seed_owner_and_creds()
  _seed_chat(cid, messages=[{"role": "user", "content": "hi", "ts": 1}],
             running="running")
  _seed_run(run_token, cid)
  _patch_claude_runner(monkeypatch, text=f'{START}\n{{"digest_entry": "Noted."}}\n{END}\n')

  chat_mod.mark_starting(cid)
  gen = chat_mod.current_run_generation(cid)
  _run_real_chat(cid, run_token=run_token, run_gen=gen)
  _drain_actor()

  state = _load(cid)
  assert not [
    block for message in state["messages"] if message.get("role") == "assistant"
    for block in message.get("blocks", []) if block.get("type") == "error"
  ]
  assert _run_outcomes(cid)[run_token] == "completed"


# -- 2. terminal write failure LEAVES the marker (+ reconcile repairs) ---
def test_terminal_finalize_failure_leaves_marker_then_reconcile_repairs(
  monkeypatch
):
  """A forced Finalize ack failure leaves the marker SET (running), drains
  NO queue, schedules NO continuation; a subsequent reconcile-after-restart
  clears the marker, PRESERVES the queued message (it self-heals on the next
  send, bug #2), and appends an interrupted-turn note."""
  _seed_owner_and_creds()
  _seed_chat(
    "t2", messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "queued", "ts": 3}],
    running="running",
  )
  _patch_claude_runner(monkeypatch)

  def _boom(db_, chat_id, blocks, *, commit=True):
    from app.chat_writer import _PersistFailed
    raise _PersistFailed("forced finalize failure")

  monkeypatch.setattr(chat_writer, "finalize_response_outcome", _boom)

  chat_mod.mark_starting("t2")
  gen = chat_mod.current_run_generation("t2")
  published = []
  _run_real_chat("t2", run_token="rt-2", run_gen=gen, published=published)
  _drain_actor()

  state = _load("t2")
  assert "error" in published
  assert "queued_turn_starting" not in published
  assert state["running"] is True, "failed terminal must LEAVE marker"
  assert len(state["pending_messages"]) == 1, "queue not consumed"
  db = SessionLocal()
  try:
    row = db.query(models.Chat).filter(models.Chat.id == "t2").one()
    unsaved_blocks = materialized_messages(row)[-1]["blocks"]
  finally:
    db.close()
  assert any(
    block.get("type") == "error"
    and "could not be saved" in block.get("message", "")
    for block in unsaved_blocks
  ), "the finalize failure must submit a durable PersistError snapshot"

  # Reconcile-after-restart: the registry is empty (the run finished), so
  # reconcile sees the stranded marker and repairs it.
  chat_mod.registry.reset_for_tests()
  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()
  assert "t2" in reconciled
  state = _load("t2")
  assert state["running"] is False, "reconcile must clear the marker"
  assert [m["content"] for m in state["pending_messages"]] == ["queued"], (
    "reconcile PRESERVES the queue (bug #2); it drains on the next send"
  )
  err = [b for b in state["messages"][-1]["blocks"] if b["type"] == "error"]
  assert any("paused" in block["message"].lower() for block in err)


def test_terminal_failure_does_not_overwrite_a_fresh_turn(monkeypatch):
  """A run disowned during its failed finalize may still notify its old
  broadcast, but must not persist its stale snapshot over the fresh owner."""
  _seed_owner_and_creds()
  _seed_chat(
    "t2-fresh", messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[], running="running", run_token="rt-2-stale",
  )
  _patch_claude_runner(monkeypatch)

  chat_mod.mark_starting("t2-fresh")
  gen = chat_mod.current_run_generation("t2-fresh")

  def _fail_after_reclaim(db_, chat_id, blocks, *, commit=True):
    from app.chat_writer import StartTurn, _PersistFailed
    chat_mod.bump_run_generation(chat_id)
    writer = get_writer()
    # This hook already runs on the actor thread. Use its domain handlers to
    # land the successor inside the Finalize ack window without writing the
    # chat JSON columns directly or deadlocking on another queued command.
    writer._start_turn(db_, StartTurn(
      chat_id=chat_id,
      run_token="rt-2-successor",
      user_msg={"role": "user", "content": "fresh question", "ts": 9},
    ))
    writer._persist_live_message(db_, chat_id, {
      "id": "rt-2-successor",
      "role": "assistant",
      "blocks": [{"type": "text", "content": "fresh answer"}],
    })
    raise _PersistFailed("fresh turn reclaimed the chat")

  monkeypatch.setattr(
    chat_writer, "finalize_response_outcome", _fail_after_reclaim,
  )

  published = []
  _run_real_chat(
    "t2-fresh", run_token="rt-2-stale", run_gen=gen,
    published=published,
  )
  _drain_actor()

  assert "error" in published
  db = SessionLocal()
  try:
    row = db.query(models.Chat).filter(models.Chat.id == "t2-fresh").one()
    messages = materialized_messages(row)
    active_assistant_message_id = row.active_assistant_message_id
  finally:
    db.close()
  assert active_assistant_message_id == "rt-2-successor"
  assert messages[-1]["blocks"] == [
    {"type": "text", "content": "fresh answer"}
  ]
  assert not any(
    block.get("type") == "error"
    and "could not be saved" in block.get("message", "")
    for message in messages
    if message.get("role") == "assistant"
    for block in message.get("blocks", [])
  ), "a disowned run must not replace the fresh owner's live snapshot"


# -- 3. await_ack boundary trips mid-promote (small-timeout seam) --------
def test_promote_ack_timeout_leaves_marker_then_reconcile_resolves(
  monkeypatch
):
  """Latch the actor inside `_promote_pending` AFTER dispatch so its commit
  blocks past a deterministically-small ACK_TIMEOUT_SECS. The drain's
  await_ack times out → FAILED_LEAVE_MARKER: no continuation, marker left.
  Then the latched commit is released (it lands behind the caller's back —
  the accept-and-document outcome), and a reconcile-after-restart resolves
  the promoted-but-unscheduled turn."""
  _seed_owner_and_creds()
  _seed_chat(
    "t3",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "queued", "ts": 3}],
    running="running",
  )
  # No streamed text → finalize() is a no-op, so the turn reaches the drain
  # (the promote) which is what we're latching.
  _patch_claude_runner(monkeypatch, text=None)

  # Only promotion is fault-injected. Setup, finalization and the simulated
  # restart must keep their normal deadline even on a busy CI runner.
  orig_promote_call = chat_queue.promote_pending_messages_locked

  async def short_promote_timeout(*args, **kwargs):
    with monkeypatch.context() as patch:
      patch.setattr(chat_writer, "ACK_TIMEOUT_SECS", 0.2)
      return await orig_promote_call(*args, **kwargs)

  monkeypatch.setattr(chat_queue, "promote_pending_messages_locked", short_promote_timeout)

  writer = get_writer()
  release = threading.Event()
  entered = threading.Event()
  orig_promote = writer._promote_pending

  def latched_promote(db, cmd):
    entered.set()
    release.wait(timeout=10)  # block the actor inside the commit
    return orig_promote(db, cmd)

  writer._promote_pending = latched_promote

  scheduled = []
  orig_sched = chat_mod._schedule_continuation
  chat_mod._schedule_continuation = lambda **kw: scheduled.append(kw)

  chat_mod.mark_starting("t3")
  gen = chat_mod.current_run_generation("t3")
  published = []
  try:
    _run_real_chat("t3", run_token="rt-3", run_gen=gen, published=published)
  finally:
    # The ack already timed out; release the latch so the commit lands behind
    # the caller's back (the accept-and-document landed-after-timeout case),
    # then restore.
    release.set()
    _drain_actor()
    writer._promote_pending = orig_promote
    chat_mod._schedule_continuation = orig_sched

  # The caller saw the timeout: no continuation scheduled, transport error
  # surfaced, marker LEFT set.
  assert entered.is_set(), "the timeout must exercise the latched promotion"
  assert scheduled == [], "a timed-out promote must NOT schedule a continuation"
  assert "queued_turn_starting" not in published
  assert "error" in published
  state = _load("t3")
  assert state["running"] is True, "timed-out promote must LEAVE marker"

  # Reconcile-after-restart resolves whichever outcome the latched commit
  # produced (here it landed after the timeout: the head moved into messages
  # + the marker stayed set). Reconcile clears the marker + appends the
  # interrupted-turn note; the chat converges to a non-spinning state.
  chat_mod.registry.reset_for_tests()
  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()
  assert "t3" in reconciled
  state = _load("t3")
  assert state["running"] is False
  assert state["pending_messages"] == []
  assert state["messages"][-1]["role"] == "assistant"
  assert any(b["type"] == "error" for b in state["messages"][-1]["blocks"])


# -- 4. drain-lock bound exceeded (small TERMINAL_LOCK_TIMEOUT seam) -----
def test_drain_lock_bound_exceeded_leaves_marker_then_reconcile_clears(
  monkeypatch
):
  """Hold the per-chat queue lock from another task longer than a
  deterministically-small TERMINAL_LOCK_TIMEOUT_SECS. The drain's bounded
  lock acquisition trips → FAILED_LEAVE_MARKER: bounded return, no
  continuation, marker left. A reconcile-after-restart then clears it."""
  _seed_owner_and_creds()
  _seed_chat(
    "t4",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "queued", "ts": 3}],
    running="running",
  )
  _patch_claude_runner(monkeypatch, text=None)
  # Small terminal-lock bound so the held lock trips it deterministically.
  monkeypatch.setattr(chat_queue, "TERMINAL_LOCK_TIMEOUT_SECS", 0.2)

  scheduled = []
  orig_sched = chat_mod._schedule_continuation
  chat_mod._schedule_continuation = lambda **kw: scheduled.append(kw)

  chat_mod.mark_starting("t4")
  gen = chat_mod.current_run_generation("t4")
  published = []

  async def drive():
    # Hold the lock for longer than the bound so the terminal drain's
    # acquisition times out.
    lock = chat_queue.get_lock("t4")
    await lock.acquire()
    try:
      await chat_mod.run_chat(
        [chat_mod.schemas.ChatMessage(role="user", content="hi")],
        chat_id="t4", session_id="sess", provider_id="claude",
        run_gen=gen, run_token="rt-4",
      )
    finally:
      lock.release()

  bc = create_broadcast("t4")
  orig = bc.publish
  bc.publish = lambda e: (published.append(e.get("type")), orig(e))[1]
  try:
    asyncio.run(drive())
  finally:
    chat_mod._schedule_continuation = orig_sched
  _drain_actor()

  assert scheduled == [], "a lock-bound timeout must NOT schedule a continuation"
  assert "queued_turn_starting" not in published
  assert "error" in published
  state = _load("t4")
  assert state["running"] is True, "lock-bound timeout must LEAVE marker"
  assert len(state["pending_messages"]) == 1, "queue not consumed on timeout"

  # Reconcile-after-restart clears it.
  chat_mod.registry.reset_for_tests()
  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()
  assert "t4" in reconciled
  assert _load("t4")["running"] is False


# -- 5a. appended scrub: orphan removed by identity, neighbours survive --
def test_failed_question_commit_appended_scrub_by_identity(monkeypatch):
  """A failed QuestionCommit where the question was APPENDED: only that
  block is removed (by identity), the prior text block and a block appended
  DURING the ACK wait (a concurrent same-loop append) both survive, and no
  orphan card is persisted by a later Finalize.

  The concurrent append is injected WHILE publish_question is awaiting the
  QuestionCommit ack (the window the wrong tail-slice scrub would have
  clobbered): we latch the actor's commit handler, run publish_question as a
  task, append the text block while the handler is blocked, then release the
  latch so the commit fails — exercising the exact interleaving the
  identity-based scrub guards against."""
  _seed_chat("t5a", messages=[{"role": "user", "content": "hi", "ts": 1}])
  bc = ChatBroadcast("t5a")
  sink = chat_mod._ChatEventSink(bc, "t5a", run_token="rt-5a")
  sink.publish({"type": "text", "content": "thinking"})

  # Latch the actor's QuestionCommit handler so it blocks INSIDE the commit
  # (after dispatch, while publish_question awaits the ack), then fails. While
  # it is blocked, a concurrent same-loop append lands.
  in_commit = threading.Event()
  release = threading.Event()
  real_apply = chat_writer._apply_last_assistant_message

  def latched_boom(db_, chat_id, snapshot):
    in_commit.set()
    release.wait(timeout=10)
    from app.chat_writer import _PersistFailed
    raise _PersistFailed("forced question-commit failure")

  monkeypatch.setattr(chat_writer, "_apply_last_assistant_message", latched_boom)

  published = []
  orig = bc.publish
  bc.publish = lambda e: (published.append(e.get("type")), orig(e))[1]

  async def go():
    task = asyncio.create_task(sink.publish_question(
      {"type": "question", "question_id": "q1",
       "questions": [{"id": "q1", "question": "Color?"}]}
    ))
    # Wait until the actor is blocked INSIDE the commit (the ack is pending),
    # then inject the concurrent append DURING the ACK wait.
    while not in_commit.is_set():
      await asyncio.sleep(0.005)
    sink.publish({"type": "text", "content": " more"})
    # Release the latch so the commit fails and the scrub undo runs.
    release.set()
    with pytest.raises(Exception):
      await task

  asyncio.run(go())

  # The orphan question block is gone; neither neighbour (the prior "thinking"
  # text, nor the " more" text appended DURING the ACK wait) was collaterally
  # deleted.
  assert all(b.get("type") != "question" for b in sink.assistant_blocks), (
    sink.assistant_blocks
  )
  texts = [b.get("content") for b in sink.assistant_blocks
           if b.get("type") == "text"]
  joined = "".join(texts)
  assert "thinking" in joined, "prior text block must survive the scrub"
  assert "more" in joined, (
    "a text block appended DURING the ACK wait must survive the identity scrub"
  )
  assert "question" not in published, "the card must NOT be broadcast"

  # A subsequent Finalize persists NO question card (the scrub held).
  monkeypatch.setattr(chat_writer, "_apply_last_assistant_message", real_apply)
  asyncio.run(sink.finalize())
  _drain_actor()
  blocks = _load("t5a")["messages"][-1].get("blocks") or []
  assert all(b.get("type") != "question" for b in blocks), blocks


# -- 5b. coalesced scrub: prior payload restored, nothing else deleted ---
def test_failed_question_commit_coalesced_scrub_restores_fields(monkeypatch):
  """A failed QuestionCommit where the question COALESCED into a
  pre-existing block (same identity, changed payload): the existing block
  stays present, its prior payload is restored, and nothing else is
  deleted."""
  _seed_chat("t5b", messages=[{"role": "user", "content": "hi", "ts": 1}])
  bc = ChatBroadcast("t5b")
  sink = chat_mod._ChatEventSink(bc, "t5b", run_token="rt-5b")

  # First, a SUCCESSFUL question commit so a question block with identity
  # "q1" already exists in assistant_blocks with its original payload.
  async def first():
    await sink.publish_question(
      {"type": "question", "question_id": "q1",
       "questions": [{"id": "q1", "question": "Color?"}]}
    )

  asyncio.run(first())
  _drain_actor()
  existing = [b for b in sink.assistant_blocks if b.get("type") == "question"]
  assert len(existing) == 1
  original_questions = list(existing[0]["questions"])

  # Now force the NEXT commit (a coalescing update to the SAME identity with
  # a changed payload) to fail.
  fail = {"on": True}
  real_apply = chat_writer._apply_last_assistant_message

  def maybe_boom(db_, chat_id, snapshot):
    if fail["on"]:
      from app.chat_writer import _PersistFailed
      raise _PersistFailed("forced coalesced-commit failure")
    return real_apply(db_, chat_id, snapshot)

  monkeypatch.setattr(chat_writer, "_apply_last_assistant_message", maybe_boom)

  async def second():
    with pytest.raises(Exception):
      await sink.publish_question(
        {"type": "question", "question_id": "q1",
         "questions": [{"id": "q1", "question": "Color?",
                        "options": ["red", "blue"]}]}
      )

  asyncio.run(second())

  qs = [b for b in sink.assistant_blocks if b.get("type") == "question"]
  assert len(qs) == 1, "the pre-existing block must NOT be deleted"
  assert qs[0]["questions"] == original_questions, (
    "the coalesced scrub must restore the prior payload, not the failed one"
  )
  assert qs[0].get("question_id") == "q1"


# -- 6. Stop handoff: marker clears only after terminal persistence ------
def test_stop_handoff_clears_only_immediate_successor_marker(monkeypatch):
  """A Stop-bumped run reaches the terminal transition with we_own_gen=False
  (STALE_NO_ACTION — no promotion). `run_chat`'s finally clears the marker
  for the immediate successor generation it still owns; a NEWER run's marker
  is never cleared."""
  _seed_owner_and_creds()
  _seed_chat(
    "t6", messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[], running="running",
  )
  _seed_run("rt-6", "t6")
  _patch_claude_runner(monkeypatch)

  chat_mod.mark_starting("t6")
  gen = chat_mod.current_run_generation("t6")
  # Simulate Stop exactly as stop_chat_for does for an active handle: register
  # the stopped-generation handoff, bump the generation, AND release _starting
  # (stop_chat_for calls registry.discard_starting at the end). Releasing
  # _starting is load-bearing for the Stop-handoff clear gate — a leftover claim would
  # read as "a newer owner reclaimed the chat" and (correctly) suppress the
  # clear, which is why a faithful Stop simulation must drop it here.
  chat_mod._clear_after_terminal_generation["t6"] = gen
  successor_gen = chat_mod.bump_run_generation("t6")
  assert successor_gen == gen + 1
  chat_mod.discard_starting("t6")

  published = []
  _run_real_chat("t6", run_token="rt-6", run_gen=gen, published=published)
  _drain_actor()

  # The dying run did NOT promote a queue / schedule a continuation, and the
  # Stop-handoff clear ran for the immediate successor generation.
  assert "queued_turn_starting" not in published
  assert _load("t6")["running"] is False, (
    "Stop handoff must clear the marker after terminal persistence"
  )
  assert _run_outcomes("t6") == {"rt-6": "stopped"}

  # A newer run's marker must NEVER be cleared by a stale Stop-bumped run.
  _seed_chat("t6b", running="running")
  chat_mod._clear_after_terminal_generation["t6b"] = 0  # stopped gen 0
  chat_mod.bump_run_generation("t6b")  # successor gen 1 (the immediate one)
  chat_mod.bump_run_generation("t6b")  # a NEWER run claimed gen 2
  published_b = []
  # This run owns gen 0 but the current gen is now 2 (not 0+1=1), so it is a
  # stale run and must touch nothing.
  bc = create_broadcast("t6b")
  orig = bc.publish
  bc.publish = lambda e: (published_b.append(e.get("type")), orig(e))[1]
  asyncio.run(
    chat_mod.run_chat(
      [chat_mod.schemas.ChatMessage(role="user", content="hi")],
      chat_id="t6b", session_id="sess", provider_id="claude",
      run_gen=0, run_token="rt-6b",
    )
  )
  _drain_actor()
  assert _load("t6b")["running"] is True, (
    "a stale Stop-bumped run must NOT clear a newer run's marker"
  )


# -- 7. unsupported runtime cleanup: marker cleared, pending held --------
@pytest.mark.parametrize("superseded", [None, "before_close", "during_close"])
def test_unsupported_provider_cleanup_clears_marker_and_holds_pending(monkeypatch, superseded):
  """An unsupported provider hits the setup-error terminal cleanup: the
  pending queue is held durably, the marker is cleared before the
  registry release, and no continuation is scheduled."""
  _seed_owner_and_creds()
  _seed_chat(
    "t7", messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "queued", "ts": 3, "_owner_input_at": "2026-11-06T10:00:00+00:00"}],
    running="running",
  )

  # Force an unsupported provider: stub registered_provider to return a provider
  # whose name matches neither SDK branch and whose check_auth passes.
  auth_checked = []
  class _Unsupported:
    name = "Bogus"

    def check_auth(self, data_dir):
      auth_checked.append(True)
      return None

    def build_env(self, **kwargs):
      return {}

    def resolve_selection(self, model, effort):
      return model, effort

  monkeypatch.setattr(chat_mod, "registered_provider", lambda pid: _Unsupported())

  def runtime_kind(_provider):
    if superseded == "before_close" and auth_checked:
      # A fresh generation owns the chat by the unsupported-runtime boundary.
      chat_mod.bump_run_generation("t7")
      chat_mod.discard_starting("t7")
      assert chat_mod.registry.mark_starting("t7")
      auth_checked.clear()
    return "unsupported"

  monkeypatch.setattr(chat_mod, "provider_runtime_kind", runtime_kind)
  closed = []

  async def close(chat_id):
    closed.append((chat_id, chat_mod._browser_lifecycle_lock(chat_id).locked(),
                   chat_mod.registry.is_alive(chat_id), _load(chat_id)["running"]))
    if superseded == "during_close":
      chat_mod.bump_run_generation(chat_id)
      chat_mod.discard_starting(chat_id)
      assert chat_mod.registry.mark_starting(chat_id)
      await chat_writer.await_ack(get_writer().submit(chat_writer.StartTurn(
        chat_id=chat_id, run_token="rt-t7-successor",
        user_msg={"role": "user", "content": "successor", "ts": 9},
      )))

  monkeypatch.setattr(chat_mod, "_close_browser_session", close)

  scheduled = []
  orig_sched = chat_mod._schedule_continuation
  chat_mod._schedule_continuation = lambda **kw: scheduled.append(kw)

  chat_mod.mark_starting("t7")
  gen = chat_mod.current_run_generation("t7")
  published = []
  try:
    _run_real_chat("t7", run_token="rt-7", run_gen=gen, published=published)
  finally:
    chat_mod._schedule_continuation = orig_sched
  _drain_actor()

  assert "error" in published
  assert "queued_turn_starting" not in published
  assert scheduled == []
  state = _load("t7")
  if superseded:
    expected = [] if superseded == "before_close" else [("t7", True, True, True)]
    assert closed == expected, "only the current owner may close browsers under the gate"
    assert state["running"] is True
    assert len(state["pending_messages"]) == 1
    assert state["messages"][-1]["role"] == "user"
    if superseded == "during_close":
      assert state["messages"][-1]["content"] == "successor"
      assert _run_outcomes("t7")["rt-t7-successor"] == "running"
    assert chat_mod.registry.is_alive("t7")
    return
  assert closed == [("t7", True, True, True)], (
    "browser cleanup must hold the lifecycle gate before terminal ownership is released"
  )
  assert state["running"] is False, "unsupported cleanup must clear marker"
  assert state["pending_messages"] == [{"role": "user", "content": "queued", "ts": 3, "_owner_input_at": "2026-11-06T10:00:00+00:00", "held": True}], "pending is held for the owner"
  assert state["messages"][-1]["blocks"] == [{
    "type": "error",
    "message": "Provider 'Bogus' has no supported runtime.",
  }]
  assert not chat_mod.registry.is_alive("t7"), "registry released"


# -- 8. actor fatal: bounded failure, marker left, reconcile repairs -----
def test_actor_fatal_leaves_marker_then_reconcile_repairs(monkeypatch):
  """When the writer actor is fatal, every terminal ack fails fast (bounded,
  not a hang): the turn surfaces a transport error, schedules no
  continuation, and LEAVES the marker set. A reconcile-after-restart then
  repairs it."""
  _seed_owner_and_creds()
  _seed_chat(
    "t8", messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "queued", "ts": 3}],
    running="running",
  )
  _patch_claude_runner(monkeypatch)

  # Drive the actor fatal so its Finalize ack fails immediately (the bounded
  # failure path — no 65s wait).
  get_writer()._go_fatal()

  scheduled = []
  orig_sched = chat_mod._schedule_continuation
  chat_mod._schedule_continuation = lambda **kw: scheduled.append(kw)

  chat_mod.mark_starting("t8")
  gen = chat_mod.current_run_generation("t8")
  published = []
  try:
    _run_real_chat("t8", run_token="rt-8", run_gen=gen, published=published)
  finally:
    chat_mod._schedule_continuation = orig_sched

  assert "error" in published
  assert "queued_turn_starting" not in published
  assert scheduled == []
  state = _load("t8")
  assert state["running"] is True, "actor-fatal terminal must LEAVE marker"
  assert len(state["pending_messages"]) == 1, "queue not consumed"

  # Reconcile-after-restart: boot replaces the fatal actor before submitting
  # the must-persist startup repair through that new single writer.
  chat_mod.registry.reset_for_tests()
  chat_writer.start_writer(SessionLocal)
  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()
  assert "t8" in reconciled
  state = _load("t8")
  assert state["running"] is False
  assert [m["content"] for m in state["pending_messages"]] == ["queued"], (
    "reconcile PRESERVES the queue (bug #2); it drains on the next send"
  )


# -- 9. post-promote continuation scheduling failure LEAVES marker ---------
def test_continuation_schedule_failure_after_promote_leaves_marker(monkeypatch):
  """The promote landed (the queued head moved into `messages` and the
  continuation's run marker was set by PromotePending), but spawning the
  continuation task then raises. The turn is now promoted-but-unscheduled, so
  the marker MUST be left set (NOT cleared) — clearing it would strand the
  promoted turn with no recovery handle. A transport error + done is surfaced
  on the continuation's broadcast, and a reconcile-after-restart recovers the
  promoted-but-unscheduled turn (appends an interrupted-turn note + clears)."""
  _seed_owner_and_creds()
  _seed_chat(
    "t9",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "queued", "ts": 3}],
    running="running",
  )
  _patch_claude_runner(monkeypatch)

  # Force the continuation scheduling to raise AFTER the promote lands.
  # `_schedule_continuation` builds its broadcast via chat.py's module-level
  # `create_broadcast`; making that raise simulates a scheduling failure that
  # occurs once the promote (in drain_and_release) has already committed.
  boom_calls = {"n": 0}
  real_create = chat_mod.create_broadcast

  def boom_create(chat_id_):
    boom_calls["n"] += 1
    raise RuntimeError("forced continuation scheduling failure")

  monkeypatch.setattr(chat_mod, "create_broadcast", boom_create)

  chat_mod.mark_starting("t9")
  gen = chat_mod.current_run_generation("t9")
  published = []
  _run_real_chat("t9", run_token="rt-9", run_gen=gen, published=published)
  _drain_actor()

  assert boom_calls["n"] == 1, "the continuation scheduler must have been hit"
  # The drain promoted the head (queued_turn_starting was emitted before the
  # continuation spawn), so the promote DID land before the failure.
  assert "queued_turn_starting" in published
  state = _load("t9")
  assert state["running"] is True, (
    "a promoted-but-unscheduled turn MUST leave the marker set"
  )
  # The promote moved the head into messages — the user message is now last.
  assert state["pending_messages"] == [], "the head was promoted out of pending"
  assert state["messages"][-1]["content"] == "queued"

  # Reconcile-after-restart recovers the promoted-but-unscheduled turn.
  monkeypatch.setattr(chat_mod, "create_broadcast", real_create)
  chat_mod.registry.reset_for_tests()
  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()
  assert "t9" in reconciled
  state = _load("t9")
  assert state["running"] is False, "reconcile must clear the marker"
  assert state["messages"][-1]["role"] == "assistant"
  assert any(b["type"] == "error" for b in state["messages"][-1]["blocks"])


# -- 10. Stop-handoff clear must NOT erase a racing fresh marker ------------
def test_stop_handoff_clear_does_not_erase_racing_fresh_start_turn_marker(
  monkeypatch
):
  """The critical race the brief flags: a dying Stop-bumped run is about to
  clear the marker for the immediate successor generation it owns, but a FRESH
  StartTurn (a new send) raced in first via `mark_starting`. Because
  `mark_starting` does NOT bump the generation, the dying run's gen-only check
  (`current == run_gen + 1`) STILL passes even though a new run now owns the
  chat — so the old (gen-only, outside-the-lock) clear would wipe the new run's
  marker. The fix re-checks ownership UNDER the bounded queue lock and requires
  that no newer owner has reclaimed the chat (`not is_chat_running`); the fresh
  send's mark_starting makes the chat alive again, so the dying run leaves the
  marker. The new run's marker SURVIVES."""
  _seed_owner_and_creds()
  _seed_chat("t10", messages=[{"role": "user", "content": "hi", "ts": 1}],
             pending=[], running="running")
  _patch_claude_runner(monkeypatch)

  # Set up the dying run as a Stop handoff: it owns `gen`; Stop bumped to the
  # immediate successor (gen + 1) and registered the stopped-generation handoff
  # exactly as stop_chat_for does for an active handle. (stop_chat_for releases
  # _starting at the end, so the chat is idle and a fresh send can claim it.)
  chat_mod.mark_starting("t10")
  gen = chat_mod.current_run_generation("t10")
  chat_mod._clear_after_terminal_generation["t10"] = gen
  chat_mod.bump_run_generation("t10")  # Stop's immediate successor: gen + 1
  chat_mod.discard_starting("t10")  # Stop released _starting; chat now idle

  # A FRESH send claims the now-idle chat: mark_starting succeeds (NO gen bump,
  # by design) and a StartTurn re-sets the durable marker under the new run's
  # token. The new run is in flight (mark_starting kept _starting set), so the
  # chat is alive again at gen + 1 — exactly the state where the dying run's
  # gen-only check is ambiguous.
  assert chat_mod.mark_starting("t10") is True
  assert chat_mod.current_run_generation("t10") == gen + 1, (
    "mark_starting must NOT bump the generation (the race precondition)"
  )
  from app.chat_writer import StartTurn, await_ack, get_writer

  async def _set_fresh_marker():
    ack = get_writer().submit(StartTurn(
      chat_id="t10", run_token="rt-10-fresh",
      user_msg={"role": "user", "content": "fresh", "ts": 9},
    ))
    await await_ack(ack)

  asyncio.run(_set_fresh_marker())
  assert _load("t10")["running"] is True, "fresh StartTurn set marker"

  # Now the dying Stop-bumped run reaches its finally. Its gen-only check
  # (current == run_gen + 1) still passes, but the lock-gated is_chat_running
  # re-check must observe the fresh owner and SKIP the clear.
  published = []
  _run_real_chat("t10", run_token="rt-10", run_gen=gen, published=published)
  _drain_actor()

  state = _load("t10")
  assert state["running"] is True, (
    "the dying Stop-bumped run must NOT clear the racing fresh run's marker"
  )
  # The fresh owner is still alive (its run never ran here — we only set its
  # marker), so the chat remains claimed.
  assert chat_mod.is_chat_running("t10")


# -- 10b. stale finalize must NOT append after a fresh turn's user msg -------
def test_stale_dying_run_does_not_finalize_after_fresh_turn_claimed(monkeypatch):
  """The bug the corrected fix closes: a Stop-superseded dying run reaches
  `_complete_turn` WITH accumulated assistant_blocks while a FRESH turn has
  already claimed the chat (registry alive via `mark_starting`, a new user
  message is the last persisted row). Without the stale-finalize guard, the
  dying run's `finalize()` appends its stale assistant content AFTER the fresh
  user message (`_apply_last_assistant_message`'s else-branch append), so the
  transcript reads user-fresh / assistant-stale and the fresh turn's response
  later lands out of order. The guard makes `_complete_turn` SKIP finalize and
  return STALE_NO_ACTION, leaving the fresh user message as the last row.

  This is the case-6 (legit Stop handoff finalizes) / case-10 (Stop-handoff
  clear must not erase a racing marker) discriminator turned on the FINALIZE
  decision: the dying run shares the Stopped generation `run_gen + 1` with a
  clean Stop handoff, so generation alone can't tell them apart — the
  `registry.is_alive` re-check (the fresh `mark_starting`) is what does."""
  _seed_owner_and_creds()
  _seed_chat("t10c", messages=[{"role": "user", "content": "hi", "ts": 1}],
             pending=[], running="running")

  chat_mod.mark_starting("t10c")
  gen = chat_mod.current_run_generation("t10c")

  from app.chat_writer import StartTurn, await_ack, get_writer

  # The dying run's gen is CURRENT at `_run_chat_impl`'s entry guard (so it gets
  # past it and into the runner). Stop + the fresh reclaim happen DURING the
  # stream — modelled by doing them inside the fake runner, after it has
  # accumulated assistant content into the sink but before `_complete_turn`.
  # This is the real ordering: a turn already streaming when Stop+resend lands.
  async def fake_runner(*, bc, **kwargs):
    bc.publish({"type": "text", "content": "stale dying-run answer"})
    # Stop the dying run exactly as stop_chat_for does for an active handle:
    # register the stopped-generation handoff, bump to the immediate successor,
    # and release _starting so a fresh send can claim the now-idle chat.
    chat_mod._clear_after_terminal_generation["t10c"] = gen
    chat_mod.bump_run_generation("t10c")  # Stop's immediate successor: gen + 1
    chat_mod.discard_starting("t10c")
    # A FRESH send claims the chat: a registry _starting claim (NO gen bump, by
    # design) makes the registry alive again at gen + 1, and a StartTurn re-sets
    # the marker AND appends the fresh user message — so the last persisted row
    # is now a USER message, the exact precondition for the else-branch stale
    # append. We use the registry primitive directly (not the chat_mod
    # mark_starting wrapper) because the dying run's broadcast is still running
    # mid-stream, so the wrapper's is_chat_running gate would refuse — but the
    # discriminator deliberately keys on registry.is_alive, not is_chat_running,
    # exactly so this fresh _starting claim is observed regardless of the dying
    # broadcast's lifecycle.
    assert chat_mod.registry.mark_starting("t10c") is True
    assert chat_mod.current_run_generation("t10c") == gen + 1
    assert chat_mod.registry.is_alive("t10c")
    ack = get_writer().submit(StartTurn(
      chat_id="t10c", run_token="rt-10c-fresh",
      user_msg={"role": "user", "content": "fresh question", "ts": 9},
    ))
    await await_ack(ack)
    return {"session_id": "sess", "cost_usd": 0.0}

  import app.claude_sdk_runner as csr
  monkeypatch.setattr(csr, "run_claude_sdk_turn", fake_runner)

  # Capture the disposition the dying run's _complete_turn returns.
  dispositions = []
  real_complete_turn = chat_mod._complete_turn

  async def _capturing_complete_turn(**kwargs):
    result = await real_complete_turn(**kwargs)
    dispositions.append(result)
    return result

  monkeypatch.setattr(chat_mod, "_complete_turn", _capturing_complete_turn)

  # The dying Stop-bumped run reaches its terminal transition. It owns `gen`,
  # the current generation is gen + 1 (so we_own_gen is False), and the fresh
  # mark_starting makes the registry alive (so stop_handoff_successor is also
  # False) — the guard must SKIP finalize.
  published = []
  _run_real_chat("t10c", run_token="rt-10c", run_gen=gen, published=published)
  _drain_actor()

  assert dispositions == [chat_queue.TerminalDisposition.STALE_NO_ACTION], (
    "a dying run whose chat was reclaimed by a fresh turn must return "
    "STALE_NO_ACTION (skip finalize), not finalize stale content"
  )
  state = _load("t10c")
  # The bug: finalize would APPEND the dying run's stale assistant content
  # after the fresh user message (the else-branch append, because msgs[-1] is
  # now a user row). The fix skips finalize, so the fresh user message stays
  # the last row.
  last = state["messages"][-1]
  # StartTurn keeps display ts strictly monotonic (it may bump 9 past the
  # stale rows) — the invariant here is WHICH row is last, not its ts.
  assert (last["role"], last["content"]) == ("user", "fresh question"), (
    "the dying run must NOT append its stale assistant content after the "
    "fresh turn's user message"
  )
  # No assistant row may follow the fresh user message (the precise orphan the
  # finalize append would create). A pre-race streaming partial — written while
  # msgs[-1] was still the ORIGINAL user row — is a separate concern and lands
  # before the fresh user message, so we check ordering, not mere presence.
  fresh_idx = next(
    i for i, m in enumerate(state["messages"])
    if m.get("role") == "user" and m.get("content") == "fresh question"
  )
  assert not any(
    m.get("role") == "assistant" for m in state["messages"][fresh_idx + 1:]
  ), "no assistant row may follow the fresh turn's user message"
  # The fresh turn's marker survives untouched.
  assert state["running"] is True, (
    "the fresh turn's run marker must survive the dying run's bow-out"
  )
  assert "done" in published


def _done_events(chat_id, run_token):
  """Run `chat_id`'s turn for real and return its `done` events."""
  chat_mod.mark_starting(chat_id)
  gen = chat_mod.current_run_generation(chat_id)
  bc = create_broadcast(chat_id)
  events = []
  orig = bc.publish
  bc.publish = lambda event: (events.append(event), orig(event))[1]
  asyncio.run(chat_mod.run_chat(
    [chat_mod.schemas.ChatMessage(role="user", content="hi")],
    chat_id=chat_id, session_id="sess", provider_id="claude",
    run_gen=gen, run_token=run_token,
  ))
  _drain_actor()
  return [event for event in events if event.get("type") == "done"]


def test_done_carries_when_the_run_ended_as_chat_detail_reads_it(monkeypatch):
  """The client promotes a finished reply from the stream without a refetch,
  so the final `done` event carries the same run end time a chat detail read
  later puts on the reply's rows."""
  from app.run_end_times import run_ended_ts
  from app.routes.chats import _chat_detail_response
  _seed_owner_and_creds()
  _seed_chat("t-ended", messages=[{"role": "user", "content": "hi", "ts": 1}],
             pending=[], running="running", run_token="rt-ended")
  _patch_claude_runner(monkeypatch)

  done = _done_events("t-ended", "rt-ended")

  assert len(done) == 1
  with SessionLocal() as db:
    ended = run_ended_ts(db, "t-ended", {"rt-ended"})["rt-ended"]
    reply = _chat_detail_response(db.get(models.Chat, "t-ended"), db=db)["messages"][-1]
  assert done[0]["run_ended_ts"] == ended
  assert (reply["role"], reply["run_ended_ts"]) == ("assistant", ended)


def test_a_setup_failure_done_carries_its_run_end_too():
  """Error exits publish `done` through the same path as a normal end."""
  from app.run_end_times import run_ended_ts
  _seed_chat("t-setup", messages=[{"role": "user", "content": "hi", "ts": 1}],
             pending=[], running="running", run_token="rt-setup")  # no owner

  done = _done_events("t-setup", "rt-setup")

  with SessionLocal() as db:
    ended = run_ended_ts(db, "t-setup", {"rt-setup"}).get("rt-setup")
  assert ended is not None, "the failed setup ended its run"
  assert [event.get("run_ended_ts") for event in done] == [ended]


# -- 11. no-owner setup cleanup: marker cleared, pending held ---------------
def test_no_owner_cleanup_clears_marker_before_registry_release(monkeypatch):
  """The no-owner setup-error early return routes through the bounded
  terminal cleanup: the pending queue is held durably, the marker is
  cleared, the registry is released, and no continuation is scheduled."""
  # Seed creds but NO owner so run_chat bails at the no-owner guard (which
  # is checked before the auth guard).
  creds = (
    pathlib.Path(os.environ["DATA_DIR"]) / "cli-auth" / "claude"
    / ".credentials.json"
  )
  creds.parent.mkdir(parents=True, exist_ok=True)
  creds.write_text("{}", encoding="utf-8")
  _seed_chat(
    "t11", messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "queued", "ts": 3, "_owner_input_at": "2026-11-06T10:00:00+00:00"}],
    running="running",
  )

  scheduled = []
  orig_sched = chat_mod._schedule_continuation
  chat_mod._schedule_continuation = lambda **kw: scheduled.append(kw)

  chat_mod.mark_starting("t11")
  gen = chat_mod.current_run_generation("t11")
  published = []
  try:
    _run_real_chat("t11", run_token="rt-11", run_gen=gen, published=published)
  finally:
    chat_mod._schedule_continuation = orig_sched
  _drain_actor()

  assert "error" in published
  assert "queued_turn_starting" not in published
  assert scheduled == []
  state = _load("t11")
  assert state["running"] is False, "no-owner cleanup must clear the marker"
  assert state["pending_messages"] == [{"role": "user", "content": "queued", "ts": 3, "_owner_input_at": "2026-11-06T10:00:00+00:00", "held": True}], (
    "pending is held for the owner"
  )
  assert not chat_mod.registry.is_alive("t11"), "registry released"


# -- 12. no-agent first-run guidance ---------------------------------------
@pytest.mark.parametrize("malformed_credentials", [False, True])
def test_no_connected_agent_streams_and_persists_guidance(
  monkeypatch, malformed_credentials,
):
  """A first-run owner with no provider gets a normal durable assistant
  response instead of a transient authentication error."""
  # Seed an owner with either NO creds file or a non-UTF-8 creds file →
  # Claude check_auth returns an error without escaping into a route/runner 500.
  # The DATA_DIR tmpdir is shared across tests and conftest does not sweep
  # the creds file, so a prior _seed_owner_and_creds may have written one —
  # remove or replace it explicitly to guarantee the auth-error precondition.
  from app import auth as auth_mod

  # The container's identity broker can expose a host-connected provider even
  # when this test removes local credential files. Pin the product precondition
  # instead of inheriting the developer machine's live connection state.
  monkeypatch.setattr(
    chat_mod, "authenticated_provider_ids", lambda _data_dir: [],
  )

  creds = (
    pathlib.Path(os.environ["DATA_DIR"]) / "cli-auth" / "claude"
    / ".credentials.json"
  )
  creds.unlink(missing_ok=True)
  if malformed_credentials:
    creds.parent.mkdir(parents=True, exist_ok=True)
    creds.write_bytes(b"\xff\xfe")
  dbx = SessionLocal()
  try:
    dbx.add(models.Owner(
      username="o", hashed_password=auth_mod.hash_password("x"),
      provider="claude",
    ))
    dbx.commit()
  finally:
    dbx.close()
  _seed_chat(
    "t12", messages=[{"role": "user", "content": "hi", "ts": 1}],
    running="running",
  )
  _seed_run("rt-12", "t12")

  settlement_order = []

  async def capture_wake(_chat_id):
    settlement_order.append("wake")

  monkeypatch.setattr(
    "app.delegations.wake_parent_after_child_settled", capture_wake,
  )

  chat_mod.mark_starting("t12")
  gen = chat_mod.current_run_generation("t12")
  published = []
  _run_real_chat("t12", run_token="rt-12", run_gen=gen, published=published)
  _drain_actor()

  assert published.count("text") == 1
  assert "error" not in published
  assert published[-1] == "done"
  state = _load("t12")
  assert state["running"] is False
  assert state["messages"][-1]["role"] == "assistant"
  assert state["messages"][-1]["content"] == chat_mod.NO_AGENT_CONNECTED_MESSAGE
  assert state["messages"][-1]["blocks"] == [{
    "type": "text",
    "content": chat_mod.NO_AGENT_CONNECTED_MESSAGE,
  }]
  assert _run_outcomes("t12") == {"rt-12": "completed"}
  assert _run_metrics("rt-12") == {
    "cost_usd": 0.0,
    "input_tokens": 0,
    "output_tokens": 0,
    "total_tokens": 0,
    "usage_json": chat_mod._NO_AGENT_USAGE_METRICS,
  }
  assert settlement_order == ["wake"]
  assert not chat_mod.registry.is_alive("t12"), "registry released"


def test_no_connected_agent_promotes_queued_message(monkeypatch):
  """A send queued during the synthetic reply follows the ordinary handoff:
  the guidance finalizes first, then the queued row gets a fresh run token."""
  from app import auth as auth_mod

  monkeypatch.setattr(
    chat_mod, "authenticated_provider_ids", lambda _data_dir: [],
  )

  for creds in (
    pathlib.Path(os.environ["DATA_DIR"]) / "cli-auth" / "claude"
    / ".credentials.json",
    pathlib.Path(os.environ["DATA_DIR"]) / "cli-auth" / "codex"
    / "auth.json",
  ):
    creds.unlink(missing_ok=True)
  dbx = SessionLocal()
  try:
    dbx.add(models.Owner(
      username="o", hashed_password=auth_mod.hash_password("x"),
      provider="claude",
    ))
    dbx.commit()
  finally:
    dbx.close()
  _seed_chat(
    "t12-queued",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "queued", "ts": 3}],
    running="running",
  )
  _seed_run("rt-12-queued", "t12-queued")
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )

  chat_mod.mark_starting("t12-queued")
  gen = chat_mod.current_run_generation("t12-queued")
  published = []
  _run_real_chat(
    "t12-queued", run_token="rt-12-queued", run_gen=gen,
    published=published,
  )
  _drain_actor()

  assert published.count("text") == 1
  assert "queued_turn_starting" in published
  assert len(scheduled) == 1
  successor_token = scheduled[0]["run_token"]
  state = _load("t12-queued")
  assert state["pending_messages"] == []
  assert state["running"] is True
  assert state["messages"][-2]["content"] == chat_mod.NO_AGENT_CONNECTED_MESSAGE
  assert state["messages"][-1]["content"] == "queued"
  assert _run_outcomes("t12-queued") == {
    "rt-12-queued": "completed",
    successor_token: "running",
  }


def test_no_connected_agent_stopped_during_metrics_preserves_successor_sink(
  monkeypatch,
):
  """A Stop during the metrics ack must fence the provider-free response.

  Before an agent-backed runner starts there is no registered handle or sink.
  If Stop supersedes this run while zero metrics are being persisted, the old
  task must not resume by overwriting a fresh successor's steering sink and
  publishing obsolete guidance.
  """
  from app import auth as auth_mod

  monkeypatch.setattr(
    chat_mod, "authenticated_provider_ids", lambda _data_dir: [],
  )

  for creds in (
    pathlib.Path(os.environ["DATA_DIR"]) / "cli-auth" / "claude"
    / ".credentials.json",
    pathlib.Path(os.environ["DATA_DIR"]) / "cli-auth" / "codex"
    / "auth.json",
  ):
    creds.unlink(missing_ok=True)
  dbx = SessionLocal()
  try:
    dbx.add(models.Owner(
      username="o", hashed_password=auth_mod.hash_password("x"),
      provider="claude",
    ))
    dbx.commit()
  finally:
    dbx.close()
  _seed_chat(
    "t12-metrics-stop",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    running="running",
  )
  _seed_run("rt-12-metrics-stop", "t12-metrics-stop")

  chat_mod.mark_starting("t12-metrics-stop")
  gen = chat_mod.current_run_generation("t12-metrics-stop")
  successor_sink = object()

  async def superseding_metrics(**_kwargs):
    # Model Stop's generation handoff and release of the old starting claim,
    # followed by a fresh send claiming the same chat before the ack resumes.
    chat_mod.bump_run_generation("t12-metrics-stop")
    chat_mod.discard_starting("t12-metrics-stop")
    assert chat_mod.registry.mark_starting("t12-metrics-stop") is True
    chat_mod.register_active_sink("t12-metrics-stop", successor_sink)

  monkeypatch.setattr(chat_mod, "_record_run_metrics", superseding_metrics)
  published = []
  try:
    _run_real_chat(
      "t12-metrics-stop",
      run_token="rt-12-metrics-stop",
      run_gen=gen,
      published=published,
    )

    assert "text" not in published
    assert chat_mod.get_active_sink("t12-metrics-stop") is successor_sink
  finally:
    chat_mod.unregister_active_sink("t12-metrics-stop", successor_sink)
    chat_mod.discard_starting("t12-metrics-stop")


# -- 12a. selected-provider auth error still cleans up ----------------------
def test_auth_error_cleanup_when_another_provider_is_connected(monkeypatch):
  """A disconnected selected provider remains an error when another agent
  is connected; the no-agent guidance must not hide a real provider issue."""
  from app import auth as auth_mod

  creds = (
    pathlib.Path(os.environ["DATA_DIR"]) / "cli-auth" / "claude"
    / ".credentials.json"
  )
  creds.unlink(missing_ok=True)
  dbx = SessionLocal()
  try:
    dbx.add(models.Owner(
      username="o", hashed_password=auth_mod.hash_password("x"),
      provider="claude",
    ))
    dbx.commit()
  finally:
    dbx.close()
  _seed_chat(
    "t12-auth-error",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "queued", "ts": 3, "_owner_input_at": "2026-11-06T10:00:00+00:00"}],
    running="running",
  )
  _seed_run("rt-12-auth", "t12-auth-error")
  monkeypatch.setattr(
    chat_mod, "authenticated_provider_ids", lambda _data_dir: ["codex"],
  )

  chat_mod.mark_starting("t12-auth-error")
  gen = chat_mod.current_run_generation("t12-auth-error")
  published = []
  _run_real_chat(
    "t12-auth-error", run_token="rt-12-auth", run_gen=gen,
    published=published,
  )
  _drain_actor()

  assert "error" in published
  assert "text" not in published
  state = _load("t12-auth-error")
  assert state["running"] is False
  assert state["pending_messages"] == [{"role": "user", "content": "queued", "ts": 3, "_owner_input_at": "2026-11-06T10:00:00+00:00", "held": True}]
  assert state["messages"][-1]["blocks"]
  assert state["messages"][-1]["blocks"][-1]["type"] == "error"
  assert _run_outcomes("t12-auth-error") == {"rt-12-auth": "failed"}
  assert not chat_mod.registry.is_alive("t12-auth-error")


# -- 12b. setup-error cleanup ownership gate (the forget-wedge guard) -------
def test_setup_error_cleanup_stale_gen_does_not_clobber_successor():
  """The setup-error forget-wedge guard.

  A setup-erroring run can be superseded between `_run_chat_impl` entry and
  the cleanup by a Stop (bumps the generation) plus a fresh POST (claims the
  chat at the new generation). The cleanup keyed on the OLD run_gen must then
  touch NOTHING: clearing pending would wipe the successor's queued send and
  the unconditional forget would reset the successor's generation, stranding
  its fresh marker `running` until restart reconciliation. The gate returns
  STALE_NO_ACTION instead."""
  # Seed the SUCCESSOR's durable state: a fresh turn that set the marker, with
  # a send queued behind it.
  _seed_chat(
    "se-stale",
    messages=[{"role": "user", "content": "fresh", "ts": 1}],
    pending=[{"role": "user", "content": "queued-behind-fresh", "ts": 2}],
    running="running",
  )
  chat_mod.registry.bump_generation("se-stale")  # → 1, the setup-erroring run
  chat_mod.registry.bump_generation("se-stale")  # → 2, a Stop bumped it
  chat_mod.registry.mark_starting("se-stale")    # successor holds the slot

  disposition = asyncio.run(
    chat_mod._terminal_setup_error_cleanup(
      "se-stale", "rt-stale", 1, error_message="stale error",
    )
  )
  _drain_actor()

  assert disposition is chat_queue.TerminalDisposition.STALE_NO_ACTION
  state = _load("se-stale")
  assert state["running"] is True, "successor's marker must survive"
  assert state["pending_messages"] == [
    {"role": "user", "content": "queued-behind-fresh", "ts": 2}
  ], "successor's queued send must survive"
  assert state["messages"] == [
    {"role": "user", "content": "fresh", "ts": 1}
  ], "stale cleanup must not persist an error into the successor"
  assert chat_mod.registry.current_generation("se-stale") == 2, (
    "successor's generation must survive (not reset to reusable 0)"
  )
  assert chat_mod.registry.is_alive("se-stale"), "successor's slot kept"


def test_setup_error_cleanup_owned_gen_clears_and_forgets():
  """When this run still owns the generation, the cleanup holds the pending
  queue, clears the marker and forgets the chat (EMPTY_TERMINAL_CLEARED) — the gate
  is transparent on the common, uncontended path."""
  _seed_chat(
    "se-own",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "queued", "ts": 2, "_owner_input_at": "2026-11-06T10:00:00+00:00"}],
    running="running",
    run_token="rt-own",
  )
  gen = chat_mod.registry.bump_generation("se-own")  # → 1, this run owns it
  chat_mod.registry.mark_starting("se-own")

  disposition = asyncio.run(
    chat_mod._terminal_setup_error_cleanup(
      "se-own", "rt-own", gen, error_message="setup failed",
    )
  )
  _drain_actor()

  assert disposition is chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED
  state = _load("se-own")
  assert state["running"] is False, "owned cleanup clears the marker"
  assert state["pending_messages"] == [{"role": "user", "content": "queued", "ts": 2, "_owner_input_at": "2026-11-06T10:00:00+00:00", "held": True}], (
    "owned cleanup holds pending for the owner"
  )
  assert state["messages"][-1]["blocks"] == [
    {"type": "error", "message": "setup failed"}
  ], "owned cleanup persists the setup error before clearing the marker"
  assert chat_mod.registry.current_generation("se-own") == 0, "forgotten"
  assert not chat_mod.registry.is_alive("se-own"), "starting slot released"


# -- 13. strict marker-clear ACK timeout → FAILED_LEAVE_MARKER --------------
def test_empty_queue_marker_clear_ack_timeout_leaves_marker(monkeypatch):
  """The empty-queue terminal path issues a STRICT FinishRun. Latch the
  actor inside `_finish_run` AFTER dispatch so its commit blocks past a
  deterministically-small ACK_TIMEOUT_SECS. The strict clear's await_ack
  times out → drain_and_release raises → _complete_turn maps it to
  FAILED_LEAVE_MARKER: marker LEFT set (NOT cleared), no continuation,
  transport error surfaced. A reconcile-after-restart then clears it."""
  _seed_owner_and_creds()
  _seed_chat(
    "t13", messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[], running="running",
  )
  # Leave setup, finalization, and queue promotion at their normal timeout;
  # only the marker-clear operation should time out under a busy CI runner.
  _patch_claude_runner(monkeypatch, text=None)
  orig_finish = chat_mod._finish_run_strict

  async def short_finish_timeout(*args, **kwargs):
    with monkeypatch.context() as patch:
      patch.setattr(chat_writer, "ACK_TIMEOUT_SECS", 0.2)
      return await orig_finish(*args, **kwargs)

  monkeypatch.setattr(chat_mod, "_finish_run_strict", short_finish_timeout)

  writer = get_writer()
  release = threading.Event()
  entered = threading.Event()
  orig_clear = writer._finish_run

  def latched_clear(db, cmd):
    entered.set()
    release.wait(timeout=10)  # block the actor inside the clear commit
    return orig_clear(db, cmd)

  writer._finish_run = latched_clear

  scheduled = []
  orig_sched = chat_mod._schedule_continuation
  chat_mod._schedule_continuation = lambda **kw: scheduled.append(kw)

  chat_mod.mark_starting("t13")
  gen = chat_mod.current_run_generation("t13")
  published = []
  try:
    _run_real_chat("t13", run_token="rt-13", run_gen=gen, published=published)

    assert entered.is_set(), "timeout must reach the marker-clear operation"

    # The caller's await_ack timed out and returned FAILED_LEAVE_MARKER. The
    # latched clear has NOT committed yet (release is still unset), so the
    # marker is observably LEFT SET — the caller did not wipe it on the lost
    # ack, which is the whole point of the strict variant.
    assert scheduled == [], (
      "a timed-out marker clear must NOT schedule a continuation"
    )
    assert "queued_turn_starting" not in published
    assert "error" in published
    assert _load("t13")["running"] is True, (
      "a timed-out strict marker clear must LEAVE the marker set"
    )
  finally:
    # Release the latch — the clear now lands behind the caller's back (the
    # accept-and-document late-landing outcome; it converges the marker to
    # cleared, the same state a restart reconcile would reach).
    release.set()
    _drain_actor()
    writer._finish_run = orig_clear
    chat_mod._schedule_continuation = orig_sched

  # Late-landing clear converged the marker (the documented accept-and-document
  # outcome). Had it NOT landed (commit dropped rather than delayed), the
  # marker would stay set and a restart reconcile would clear it — both
  # outcomes are covered by reconcile's mid-commit-timeout contract.
  assert _load("t13")["running"] is False


# -- 14. malformed queue head LEAVES the marker -----------------------------------------------
def test_malformed_pending_head_leaves_marker_then_reconcile_repairs(monkeypatch):
  """A MALFORMED pending head (content that can't build a schemas.ChatMessage)
  makes `_promote_pending` RAISE rather than return promoted=None. The drain
  maps that to FAILED_LEAVE_MARKER: the run marker is LEFT set and the
  malformed message stays queued — NOT EMPTY_TERMINAL_CLEARED, which would
  clear the marker + forget the chat while work still remains (the bug). A
  reconcile-after-restart then repairs it.

  Regression: before the fix, the except branch returned promoted=None,
  indistinguishable from an empty queue, so drain_and_release cleared the
  marker and forgot the chat with the malformed message still in the queue.
  """
  _seed_owner_and_creds()
  _seed_chat(
    "tb",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    # A truthy non-string content survives the `... or ""` guard and makes
    # schemas.ChatMessage(content=[...]) raise inside _promote_pending.
    pending=[{"role": "user", "content": ["malformed"], "ts": 3}],
    running="running",
  )
  # No streamed text → finalize() is a no-op, so the turn reaches the drain
  # (the promote) which is what raises on the malformed head.
  _patch_claude_runner(monkeypatch, text=None)

  scheduled = []
  orig_sched = chat_mod._schedule_continuation
  chat_mod._schedule_continuation = lambda **kw: scheduled.append(kw)

  chat_mod.mark_starting("tb")
  gen = chat_mod.current_run_generation("tb")
  published = []
  try:
    _run_real_chat("tb", run_token="rt-b", run_gen=gen, published=published)
  finally:
    chat_mod._schedule_continuation = orig_sched
  _drain_actor()

  assert scheduled == [], "a malformed promote must NOT schedule a continuation"
  assert "queued_turn_starting" not in published
  assert "error" in published
  state = _load("tb")
  assert state["running"] is True, (
    "a malformed queue head must LEAVE the marker set, not clear it"
  )
  assert len(state["pending_messages"]) == 1, "the malformed message stays queued"

  # Reconcile-after-restart repairs it: clears the marker, PRESERVES the
  # queue (bug #2 — even a malformed entry is kept reversibly; the user can
  # cancel it from the tray, and the next-send drain's FAILED_LEAVE_MARKER
  # path already handles a malformed head), appends an interrupted-turn note.
  chat_mod.registry.reset_for_tests()
  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()
  assert "tb" in reconciled
  state = _load("tb")
  assert state["running"] is False
  assert len(state["pending_messages"]) == 1, (
    "reconcile PRESERVES the queue (bug #2), even a malformed head"
  )


# -- 15 (question wait contract). reconcile preserves an open question -------
def test_reconcile_preserves_tail_unanswered_question_card():
  """A crash after a QuestionCommit (the unanswered question block is durable)
  but before the answer no longer expires the prompt. The in-memory future died
  with the process, but the durable question remains the human handoff:
  reconcile keeps it as the tail block and inserts the interruption note before
  it so the later answer can restart a hidden continuation.
  """
  _seed_chat(
    "tq",
    messages=[
      {"role": "user", "content": "hi", "ts": 1},
      {"role": "assistant", "ts": 2, "blocks": [
        {"type": "text", "content": "thinking"},
        {"type": "question", "question_id": "q-answered",
         "questions": [{"id": "q-answered", "question": "Old?"}],
         "answers": {"Old?": "yes"}},
        {"type": "question", "question_id": "q-open",
         "questions": [{"id": "q-open", "question": "Color?"}]},
      ]},
    ],
    running="running",
  )
  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()
  assert "tq" in reconciled
  state = _load("tq")
  assert state["running"] is False
  blocks = state["messages"][-1]["blocks"]
  qids = [b.get("question_id") for b in blocks if b.get("type") == "question"]
  assert "q-open" in qids, "the open question must remain answerable"
  assert "q-answered" in qids, "an already-answered question is real transcript"
  assert any(
    b.get("type") == "text" and b.get("content") == "thinking" for b in blocks
  ), "non-question blocks must survive recovery"
  assert blocks[-1].get("question_id") == "q-open", (
    "the open question must stay at the tail"
  )
  err_idx = next(
    i for i, b in enumerate(blocks)
    if b.get("type") == "error" and "paused" in b["message"].lower()
  )
  open_idx = next(
    i for i, b in enumerate(blocks)
    if b.get("question_id") == "q-open"
  )
  assert err_idx < open_idx, "the interruption note belongs before the prompt"


# -- 16. Stop during the StartTurn commit: no spawn -----------------------------------------------
#
# These two drive send_message DIRECTLY (no TestClient) for determinism: the
# fix's observable is that the broadcast + the run_chat spawn are created
# together in the same branch, so `get_broadcast(cid)` is the bulletproof
# signal (independent of whether a run_chat monkeypatch intercepts). Creds are
# seeded + the SDK runner patched so a stray real run_chat is harmless rather
# than erroring on a missing CLI.
def _direct_send(cid):
  """Call the real send_message coroutine for `cid` with content 'hello' on a
  fresh session; returns the JSONResponse."""
  from app.routes import chats_stream
  body = chat_mod.schemas.SendMessage(content="hello")
  db = SessionLocal()
  try:
    principal = Principal(owner=db.query(models.Owner).one(), app_id=None)
    return asyncio.run(chats_stream.send_message(body, cid, principal, db))
  finally:
    db.close()


def test_stop_during_starting_does_not_spawn_superseded_turn(monkeypatch):
  """A Stop that lands DURING the initial StartTurn commit (it bumps the
  generation, clears the marker, and releases _starting while no SDK handle is
  registered yet) must NOT let send_message spawn the now-superseded turn.
  send_message captures the generation BEFORE the StartTurn await and
  revalidates after the ack; a bump means 'a Stop raced' → do not spawn (no
  broadcast, no run_chat).

  Regression: before the fix, the generation was read AFTER the ack, adopting
  Stop's bumped value, so the route spawned the already-stopped turn (with no
  durable marker).
  """
  from app.routes import chats_stream
  from app.broadcast import get_broadcast

  _seed_owner_and_creds()
  _patch_claude_runner(monkeypatch, text=None)  # harmless if run_chat runs
  cid = "bugA"
  _seed_chat(cid, messages=[], pending=[])

  spawned = []

  async def _noop(*a, **k):
    return None

  def fake_run_chat(*a, **k):
    spawned.append(k)
    return _noop()

  monkeypatch.setattr(chats_stream, "run_chat", fake_run_chat)

  # Bump the generation right after the StartTurn ack resolves (exactly what a
  # racing stop_chat_for does), inside send_message's capture→ack→revalidate
  # window. The bump is synchronous within the coroutine, so it is observed at
  # the revalidation.
  real_await_ack = chats_stream.await_ack

  async def bumping_await_ack(ack):
    result = await real_await_ack(ack)
    chat_mod.bump_run_generation(cid)
    return result

  monkeypatch.setattr(chats_stream, "await_ack", bumping_await_ack)

  resp = _direct_send(cid)
  _drain_actor()

  assert resp.status_code == 202
  assert spawned == [], (
    "a Stop that raced the StartTurn commit must not spawn the superseded turn"
  )
  assert get_broadcast(cid) is None, (
    "no broadcast may be created when a Stop raced the start (broadcast + "
    "spawn are gated together in the same branch)"
  )
  # The user message is durable (StartTurn committed it before the bump).
  state = _load(cid)
  assert state is not None and len(state["messages"]) == 1


@pytest.mark.parametrize(("provider_id", "stop_during"), [
  ("claude", "ensure_auth"),
  ("claude", "check_auth"),
  ("codex", "check_auth"),
  ("claude", "admission_ack"),
  ("codex", "admission_ack"),
  ("claude", "admission_ack_failure"),
  ("codex", "admission_ack_failure"),
])
@pytest.mark.parametrize("successor_claims_sink", [False, True])
def test_stop_during_provider_setup_does_not_dispatch_runner(
  monkeypatch, provider_id, stop_during, successor_claims_sink,
):
  """A Stop can land after run_chat's entry generation check but before the
  SDK handle is registered (for example during a preflight await). The turn
  must re-check the generation after that await; otherwise Stop returns
  success, clears the marker, and the now-untracked runner starts anyway."""
  import importlib

  cid, token = "setup-stop", "rt-setup-stop"
  _seed_provider_turn(monkeypatch, provider_id, cid, token)
  gen = chat_mod.registry.bump_generation(cid)
  dispatched = []
  stops = []
  successor_sink = object()

  async def fake_runner(*, bc, **kwargs):
    dispatched.append(kwargs)
    bc.publish({"type": "text", "content": "must not run"})
    return {"session_id": "sess", "cost_usd": 0.0}

  async def stop():
    stopped, _ = await chat_mod.stop_chat_for(cid)
    assert stopped is True
    stops.append(stop_during)
    if successor_claims_sink:
      chat_mod.register_active_sink(cid, successor_sink)

  monkeypatch.setattr(
    importlib.import_module(f"app.{provider_id}_sdk_runner"),
    f"run_{provider_id}_sdk_turn", fake_runner,
  )
  if stop_during == "ensure_auth":
    async def stopping_ensure_auth(self, data_dir):
      await stop()

    monkeypatch.setattr(type(chat_mod.registered_provider(provider_id)), "ensure_auth", stopping_ensure_auth)
  elif stop_during == "check_auth":
    real_in_threadpool = chat_mod.run_in_threadpool

    async def stopping_check_auth(function, *args, **kwargs):
      result = await real_in_threadpool(function, *args, **kwargs)
      if getattr(function, "__self__", None) is chat_mod.registered_provider(provider_id):
        await stop()
      return result

    monkeypatch.setattr(chat_mod, "run_in_threadpool", stopping_check_auth)
  else:
    real_submit = chat_writer.ChatWriterActor.submit
    admission_acks = set()
    if stop_during == "admission_ack_failure":
      def reject_admission(self, db, command):
        raise chat_writer._PersistFailed("admission commit failed")

      monkeypatch.setattr(
        chat_writer.ChatWriterActor, "_admit_provider_execution", reject_admission,
      )

    def tracked_submit(self, command):
      ack = real_submit(self, command)
      if isinstance(command, chat_writer.AdmitProviderExecution):
        admission_acks.add(ack)
      return ack

    real_await_ack = chat_mod._await_ack

    async def stopping_admission_ack(ack):
      try:
        return await real_await_ack(ack)
      finally:
        if ack in admission_acks:
          await stop()

    monkeypatch.setattr(chat_writer.ChatWriterActor, "submit", tracked_submit)
    monkeypatch.setattr(chat_mod, "_await_ack", stopping_admission_ack)

  try:
    published = []
    _run_real_chat(cid, run_token=token, run_gen=gen, provider_id=provider_id,
                   published=published)
    _drain_actor()
    assert stops == [stop_during], "the test must actually exercise Stop"
    assert "error" not in published, "Stop is not a provider failure"
    assert chat_mod.get_active_sink(cid) is (successor_sink if successor_claims_sink else None)
  finally:
    chat_mod.unregister_active_sink(cid, successor_sink)

  assert dispatched == [], (
    "a Stop during provider setup must prevent SDK dispatch before a handle "
    "exists"
  )
  state = _load(cid)
  assert state["running"] is False
  with SessionLocal() as db:
    assert db.get(models.ChatRun, token).provider_execution_admitted is (stop_during == "admission_ack")


def test_normal_send_spawns_turn(monkeypatch):
  """Control for the Stop-during-StartTurn guard: with NO racing Stop (generation unchanged
  across the StartTurn await), send_message creates the broadcast and spawns
  the turn. Proves the guard gates only the raced case, not every send."""
  from app.routes import chats_stream
  from app.broadcast import get_broadcast

  _seed_owner_and_creds()
  _patch_claude_runner(monkeypatch, text=None)
  cid = "okA"
  _seed_chat(cid, messages=[], pending=[])

  spawned = []

  async def _noop(*a, **k):
    return None

  def fake_run_chat(*a, **k):
    spawned.append(k)
    return _noop()

  monkeypatch.setattr(chats_stream, "run_chat", fake_run_chat)

  resp = _direct_send(cid)
  _drain_actor()

  assert resp.status_code == 202
  assert len(spawned) == 1, "a normal send must spawn exactly one turn"
  assert get_broadcast(cid) is not None, "a normal send creates the broadcast"


# -- 17. Stop during finalize → drain re-decides ownership UNDER its lock ----
def test_stop_during_finalize_makes_drain_bow_out_under_lock(monkeypatch):
  """The run OWNS its generation at the pre-finalize gate, but a Stop / fresh
  StartTurn lands DURING `await sink.finalize()` and bumps the generation. The
  drain no longer trusts a bool snapshotted before its lock — it re-decides
  ownership UNDER the lock from `run_gen` via the injected current-generation
  reader, so the in-finalize bump is observed and the superseded turn bows out
  (STALE_NO_ACTION): it promotes nothing, clears nothing.

  Regression: if the drain acted on the stale pre-finalize ownership (still
  True), it would promote the queued head (queued_turn_starting + a scheduled
  continuation) for a turn the in-finalize bump just superseded — double-firing
  the queue. It would also clear a marker the newer owner still needs.

  Seam: `finalize_response_outcome` is the actor-side handler the `Finalize`
  command dispatches to, so monkeypatching it to bump the generation lands the
  bump synchronously inside the `await sink.finalize()` ack window — exactly
  the "Stop/StartTurn races the finalize" interleaving. The observable is the
  OUTCOME (no promotion, no continuation, queue + marker left intact for the
  newer owner), not the internal ownership arg the drain no longer takes.
  """
  _seed_owner_and_creds()
  _seed_chat(
    "t17",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    # A pending head so a drain that WRONGLY acted as owner would promote it
    # (queued_turn_starting + a continuation) — making the bug observable.
    pending=[{"role": "user", "content": "queued", "ts": 3}],
    running="running",
  )
  # Stream text so finalize() has blocks to commit and the Finalize command is
  # actually submitted + awaited (the bump must land inside that await).
  _patch_claude_runner(monkeypatch, text="partial answer")

  chat_mod.mark_starting("t17")
  gen = chat_mod.current_run_generation("t17")

  # Bump the generation from INSIDE the finalize ack (the actor thread runs
  # finalize_response_outcome while the caller awaits sink.finalize()), then
  # delegate to the real handler so the terminal write still persists.
  real_finalize = chat_writer.finalize_response_outcome

  def bumping_finalize(db_, chat_id, blocks, *, commit=True):
    chat_mod.bump_run_generation(chat_id)
    return real_finalize(db_, chat_id, blocks, commit=commit)

  monkeypatch.setattr(chat_writer, "finalize_response_outcome", bumping_finalize)

  scheduled = []
  orig_sched = chat_mod._schedule_continuation
  chat_mod._schedule_continuation = lambda **kw: scheduled.append(kw)

  published = []
  try:
    _run_real_chat("t17", run_token="rt-17", run_gen=gen, published=published)
  finally:
    chat_mod._schedule_continuation = orig_sched
  _drain_actor()

  # The drain re-decided ownership under its lock and saw the in-finalize bump:
  # it took STALE_NO_ACTION — no promotion, no continuation, queue left for the
  # newer owner.
  assert scheduled == [], (
    "a turn superseded mid-finalize must NOT schedule a continuation"
  )
  assert "queued_turn_starting" not in published, (
    "a turn superseded mid-finalize must NOT promote the queue"
  )
  assert _load("t17")["pending_messages"] == [
    {"role": "user", "content": "queued", "ts": 3}
  ], "the superseded turn must leave the queued message untouched"
  # The superseded run must NOT clear the marker — the newer owner still needs
  # it. The drain's STALE_NO_ACTION bow-out touches nothing durable.
  assert _load("t17")["running"] is True, (
    "the superseded turn must NOT clear the marker the newer owner still holds"
  )


# -- 18. stale-reclaim bow-out: identity-keyed compare-and-clear -------------
def _arrange_stale_reclaim(chat_id):
  """Put `chat_id` in the pure stale-reclaim state and return its `gen`.

  `mark_starting` leaves the registry alive (so stop_handoff_successor's
  `not registry.is_alive` is False); bumping the generation without registering
  a Stop handoff makes we_own_gen False at the gate. With NO
  _clear_after_terminal_generation entry, stop_handoff_successor is False too —
  a fresh turn owns the chat (the pure stale-reclaim case)."""
  chat_mod.mark_starting(chat_id)
  gen = chat_mod.current_run_generation(chat_id)
  chat_mod.bump_run_generation(chat_id)  # a fresh StartTurn now owns the chat
  assert chat_mod.registry.is_alive(chat_id)
  return gen


def test_stale_reclaim_bow_out_preserves_fresh_owners_broadcast_and_browser(
  monkeypatch
):
  """FRESH OWNER PRESENT: a fresh turn already replaced the active-broadcast
  pointer with its OWN broadcast before this superseded run reaches its
  bow-out. The bow-out's identity-keyed `clear_active_broadcast_if(bc)` finds
  the pointer no longer points at this dying run's `bc`, so it PRESERVES the
  fresh owner's pointer (no clobber) and does NOT close the shared per-chat
  browser the live turn still holds.

  Regression: a blind `set_active_broadcast(None)` would erase the fresh
  turn's pointer, and an unconditional `_close_browser_session` would yank the
  shared browser out from under the live turn.

  Drives `_complete_turn` directly so the disposition return value is the
  observable, with the generation already bumped (we_own_gen False) and the
  registry still alive (stop_handoff_successor False) — the stale-reclaim path.
  """
  from app import broadcast as bc_mod

  _seed_owner_and_creds()
  _seed_chat(
    "t18a", messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[], running="running",
  )
  gen = _arrange_stale_reclaim("t18a")

  browser_closed = []

  async def spy_close(chat_id):
    browser_closed.append(chat_id)

  monkeypatch.setattr(chat_mod, "_close_browser_session", spy_close)

  bc = create_broadcast("t18a")
  published = []
  orig = bc.publish
  bc.publish = lambda e: (published.append(e.get("type")), orig(e))[1]
  sink = chat_mod._ChatEventSink(bc, "t18a", run_token="rt-18a")

  # The FRESH owner already holds the active-broadcast pointer with its OWN
  # broadcast (a different object than this dying run's `bc`).
  fresh_bc = ChatBroadcast("t18a")
  bc_mod.set_active_broadcast(fresh_bc)

  db = SessionLocal()
  try:
    disposition = asyncio.run(chat_mod._complete_turn(
      bc=bc, sink=sink, db=db, chat_id="t18a", run_gen=gen,
      provider_id="claude", cost_usd=0.0, close_browser=True,
    ))
    _drain_actor()

    assert disposition is chat_queue.TerminalDisposition.STALE_NO_ACTION
    assert "done" in published, "the bow-out still publishes its own done"
    assert bc_mod.get_active_broadcast() is fresh_bc, (
      "the bow-out must PRESERVE the fresh owner's broadcast pointer — its "
      "identity-keyed clear must not touch a pointer that isn't ours"
    )
    assert browser_closed == [], (
      "with a fresh owner present, the bow-out must NOT close the shared "
      "per-chat browser the live turn still holds"
    )
  finally:
    bc_mod.set_active_broadcast(None)


def test_stale_reclaim_bow_out_clears_pointer_but_leaves_browser_when_no_successor(
  monkeypatch
):
  """NO SUCCESSOR: the generation was bumped (e.g. by a Stop) AFTER the SDK
  runner already unregistered, so no fresh turn took over the active-broadcast
  pointer — it still points at THIS dying run's `bc`. The bow-out's
  identity-keyed `clear_active_broadcast_if(bc)` matches and releases the
  pointer (the durable, high-harm leak), rather than leaking it.

  It deliberately does NOT close the shared per-chat browser: the bow-out can't
  tell this no-successor case apart from a successor that is mid-handoff (has
  claimed the generation but not yet installed its pointer), and yanking a live
  browser is worse than a lingering Chrome in the rare no-successor case (the
  next turn / reconciliation reclaims it). Pointer freed, browser left.
  """
  from app import broadcast as bc_mod

  _seed_owner_and_creds()
  _seed_chat(
    "t18b", messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[], running="running",
  )
  gen = _arrange_stale_reclaim("t18b")

  browser_closed = []

  async def spy_close(chat_id):
    browser_closed.append(chat_id)

  monkeypatch.setattr(chat_mod, "_close_browser_session", spy_close)

  bc = create_broadcast("t18b")
  published = []
  orig = bc.publish
  bc.publish = lambda e: (published.append(e.get("type")), orig(e))[1]
  sink = chat_mod._ChatEventSink(bc, "t18b", run_token="rt-18b")

  # NO fresh owner took over: the active-broadcast pointer is still THIS run's.
  bc_mod.set_active_broadcast(bc)

  db = SessionLocal()
  try:
    disposition = asyncio.run(chat_mod._complete_turn(
      bc=bc, sink=sink, db=db, chat_id="t18b", run_gen=gen,
      provider_id="claude", cost_usd=0.0, close_browser=True,
    ))
    _drain_actor()

    assert disposition is chat_queue.TerminalDisposition.STALE_NO_ACTION
    assert "done" in published, "the bow-out still publishes its own done"
    assert bc_mod.get_active_broadcast() is None, (
      "with no successor, the bow-out's identity-keyed clear must release the "
      "pointer that is still ours rather than leaking it"
    )
    assert browser_closed == [], (
      "the bow-out must NOT close the shared browser even with no successor — it "
      "can't distinguish that from a mid-handoff successor, and a lingering Chrome "
      "is cheaper than yanking a live one"
    )
  finally:
    bc_mod.set_active_broadcast(None)


# -- 19. FinishRun is identity-keyed: a stale token can't wipe a marker --
def test_finish_run_is_identity_keyed_to_the_owning_run_token():
  """The markerless-run race. A fresh turn's StartTurn sets the marker and
  records itself (run_token) as the marker's owner. A dying run that races in
  during the window where the fresh turn has marked-starting but its handle
  isn't registered yet (so is_alive is briefly false) would otherwise clear
  the marker by chat_id, leaving the fresh turn markerless. FinishRun is
  identity-keyed: a clear naming a DIFFERENT run_token is a no-op, so the fresh
  marker survives; the owning token still clears it.
  """
  from app.chat_writer import FinishRun, StartTurn, await_ack, get_writer

  _seed_chat("t19", messages=[], pending=[])

  async def _fresh_then_stale_clear():
    a = get_writer().submit(StartTurn(
      chat_id="t19", run_token="rt-fresh",
      user_msg={"role": "user", "content": "hi", "ts": 1},
    ))
    await await_ack(a)
    # The dying run's clear names its OWN (older) token, not the fresh owner.
    a = get_writer().submit(
      FinishRun(chat_id="t19", run_token="rt-dying")
    )
    await await_ack(a)

  asyncio.run(_fresh_then_stale_clear())
  assert _load("t19")["running"] is True, (
    "a clear naming a non-owning run_token must NOT wipe the fresh marker"
  )

  async def _clear_matching():
    a = get_writer().submit(
      FinishRun(chat_id="t19", run_token="rt-fresh")
    )
    await await_ack(a)

  asyncio.run(_clear_matching())
  assert _load("t19")["running"] is False, (
    "the run_token that owns the marker still clears it"
  )


# -- 20. a tokenless FinishRun stays unconditional (reconcile/no-handoff)-
def test_tokenless_finish_run_is_unconditional():
  """A clear with run_token="" clears regardless of the recorded owner — the
  reconciliation and no-handoff paths that already know they own the marker
  must not be gated by the identity check.
  """
  from app.chat_writer import FinishRun, StartTurn, await_ack, get_writer

  _seed_chat("t20", messages=[], pending=[])

  async def _start_then_tokenless_clear():
    a = get_writer().submit(StartTurn(
      chat_id="t20", run_token="rt-owner",
      user_msg={"role": "user", "content": "hi", "ts": 1},
    ))
    await await_ack(a)
    a = get_writer().submit(FinishRun(chat_id="t20", run_token=""))
    await await_ack(a)

  asyncio.run(_start_then_tokenless_clear())
  assert _load("t20")["running"] is False, (
    "a tokenless clear clears unconditionally even with a recorded owner"
  )


# -- 21. finalize NOOP on a still-existing chat is benign (no spurious error) -
def test_finalize_noop_on_existing_chat_is_benign():
  """A concurrent ReplaceTranscript can wipe a chat's transcript mid-turn, so
  the terminal Finalize finds nothing to write and `_apply` returns NOOP — but
  the chat still EXISTS, so this is benign (nothing to save), not a persistence
  failure. The Finalize ack must resolve, not raise a spurious "could not be
  saved".
  """
  from app.chat_writer import Finalize, await_ack, get_writer

  _seed_chat("t21", messages=[], pending=[])  # exists, empty transcript

  async def _finalize():
    a = get_writer().submit(Finalize(
      chat_id="t21", run_token="rt-21",
      snapshot={"blocks": [{"type": "text", "content": "hi"}]},
    ))
    await await_ack(a)  # benign NOOP → APPLIED, so this must not raise

  asyncio.run(_finalize())


# -- 22. finalize NOOP on a missing/deleted chat stays a hard failure --------
def test_finalize_noop_on_missing_chat_raises():
  """A Finalize for a chat row that is gone (deleted mid-turn) must stay a hard
  NOOP: the dispatch raises so the turn maps to FAILED_LEAVE_MARKER and
  reconciliation handles the orphaned marker. A stray finalize must not
  silently succeed against a chat that delete already removed.
  """
  from app.chat_writer import (
    Finalize, _PersistFailed, await_ack, get_writer,
  )

  async def _finalize_missing():
    a = get_writer().submit(Finalize(
      chat_id="t22-missing", run_token="rt-22",
      snapshot={"blocks": [{"type": "text", "content": "hi"}]},
    ))
    await await_ack(a)

  with pytest.raises(_PersistFailed):
    asyncio.run(_finalize_missing())


# -- 23. finalize must NOT resurrect a soft-deleted chat ---------------------
def test_finalize_does_not_resurrect_soft_deleted_chat():
  """A Finalize enqueued just before a delete (and processed by the actor
  after deleted_at is set) must NOT append to the soft-deleted row — that would
  resurrect the deleted chat's transcript on recovery. The single core write
  helper filters deleted_at, so the finalize is a NOOP (→ hard, raises) and the
  row's transcript is left exactly as it was.
  """
  from datetime import UTC, datetime

  from app.chat_writer import (
    Finalize, _PersistFailed, await_ack, get_writer,
  )

  _seed_chat(
    "t23", messages=[{"role": "user", "content": "hi", "ts": 1}], pending=[],
  )
  # Soft-delete it (deleted_at set) while it still has a transcript — the
  # window where a pre-enqueued finalize would otherwise write to the dead row.
  db = SessionLocal()
  try:
    row = db.query(models.Chat).filter(models.Chat.id == "t23").first()
    row.deleted_at = datetime.now(UTC)
    db.commit()
  finally:
    db.close()

  async def _finalize_deleted():
    a = get_writer().submit(Finalize(
      chat_id="t23", run_token="rt-23",
      snapshot={"blocks": [{"type": "text", "content": "leaked"}]},
    ))
    await await_ack(a)

  with pytest.raises(_PersistFailed):
    asyncio.run(_finalize_deleted())

  state = _load("t23")  # _load reads by id, no deleted_at filter
  assert len(state["messages"]) == 1, "finalize must not append to a deleted chat"
  assert state["messages"][-1]["role"] == "user", "no assistant content resurrected"


# -- 24. NO chat-mutating command resurrects a soft-deleted chat -------------
def test_mutating_commands_do_not_resurrect_soft_deleted_chat():
  """A command queued before a delete and processed by the actor AFTER the
  soft-delete commits must NOT write to the dead row — it would resurrect the
  chat's transcript / set a run marker on a deleted chat (a wedged runner on a
  dead row). Every command that adds content or sets the marker now loads
  through `_active_chat` (filters deleted_at), so each raises (ack fails)
  instead. Covers the StartTurn / PromotePending / ReplaceTranscript class.
  """
  from datetime import UTC, datetime

  from app.chat_writer import (
    PromotePending, ReplaceTranscript, StartTurn, _PersistFailed,
    await_ack, get_writer,
  )

  _seed_chat(
    "t24",
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "queued", "ts": 2}],
    running=None,
  )
  # Soft-delete while it still holds a transcript + a queued message.
  db = SessionLocal()
  try:
    row = db.query(models.Chat).filter(models.Chat.id == "t24").first()
    row.deleted_at = datetime.now(UTC)
    db.commit()
  finally:
    db.close()

  async def _submit(cmd):
    await await_ack(get_writer().submit(cmd))

  for cmd in (
    StartTurn(
      chat_id="t24", run_token="rt-24",
      user_msg={"role": "user", "content": "x", "ts": 3},
    ),
    PromotePending(chat_id="t24", run_token="rt-24"),
    ReplaceTranscript(
      chat_id="t24", messages=[{"role": "user", "content": "replaced", "ts": 9}],
    ),
  ):
    with pytest.raises(_PersistFailed):
      asyncio.run(_submit(cmd))

  # The soft-deleted row is untouched: original transcript + queue intact, no
  # marker set — nothing was resurrected.
  state = _load("t24")
  assert state["messages"] == [{"role": "user", "content": "hi", "ts": 1}], (
    "no command may mutate the transcript of a soft-deleted chat"
  )
  assert len(state["pending_messages"]) == 1, "the queue must not be promoted"
  assert state["running"] is False, "no run marker on a soft-deleted chat"


def test_browser_release_precedes_continuation_and_done(monkeypatch):
  """A successor must never start before predecessor browser teardown."""
  _seed_owner_and_creds()
  _seed_chat('browser-order', messages=[{'role': 'user', 'content': 'hi', 'ts': 1}],
             pending=[{'role': 'user', 'content': 'next', 'ts': 2}], running='running')
  _patch_claude_runner(monkeypatch)
  order = []

  async def close(_chat_id):
    order.append('close-start')
    await asyncio.sleep(0)
    order.append('close-end')

  monkeypatch.setattr(chat_mod, '_close_browser_session', close)
  monkeypatch.setattr(chat_mod, '_schedule_continuation',
                      lambda **kw: order.append('successor'))
  chat_mod.mark_starting('browser-order')
  _run_real_chat('browser-order', run_token='rt-browser-order',
                 run_gen=chat_mod.current_run_generation('browser-order'))
  assert order == ['close-start', 'close-end', 'successor']


def test_browser_cleanup_cancellation_joins_before_releasing_gate(monkeypatch):
  async def scenario():
    entered, release, acquired = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def close(_chat_id):
      entered.set()
      await release.wait()

    monkeypatch.setattr(chat_mod, '_close_browser_session', close)
    owner = asyncio.create_task(chat_mod._close_turn_browser('cancel-browser', None))
    await entered.wait()
    owner.cancel()

    async def next_owner():
      async with chat_mod._browser_lifecycle_lock('cancel-browser'):
        acquired.set()

    successor = asyncio.create_task(next_owner())
    await asyncio.sleep(0)
    assert not acquired.is_set()
    owner.cancel()  # a second Stop must not cancel the cleanup worker
    await asyncio.sleep(0)
    assert not acquired.is_set()
    release.set()
    with pytest.raises(asyncio.CancelledError):
      await owner
    await successor
    assert acquired.is_set()

  asyncio.run(scenario())


def test_browser_gate_rechecks_generation_after_wait(monkeypatch):
  calls = []

  async def close(chat_id):
    calls.append(chat_id)

  monkeypatch.setattr(chat_mod, '_close_browser_session', close)

  async def scenario():
    gen = chat_mod.current_run_generation('browser-stale-gate')
    async with chat_mod._browser_lifecycle_lock('browser-stale-gate'):
      task = asyncio.create_task(chat_mod._close_turn_browser('browser-stale-gate', gen))
      await asyncio.sleep(0)
      chat_mod.bump_run_generation('browser-stale-gate')
    await task

  asyncio.run(scenario())
  assert calls == []


def test_fresh_turn_claim_during_browser_close_skips_stale_finalize(monkeypatch):
  """Shutdown awaits must precede, not invalidate, the finalize ownership gate."""
  cid = "browser-finalize-race"
  _seed_owner_and_creds()
  _seed_chat(cid, messages=[{"role": "user", "content": "hi", "ts": 1}],
             running="running", run_token="rt-browser-old")
  _patch_claude_runner(monkeypatch, text="old answer")
  chat_mod.mark_starting(cid)
  gen = chat_mod.current_run_generation(cid)
  closes = []

  async def close(chat_id):
    closes.append(chat_id)
    chat_mod._clear_after_terminal_generation[cid] = gen
    chat_mod.bump_run_generation(cid)
    chat_mod.discard_starting(cid)
    assert chat_mod.registry.mark_starting(cid)
    await chat_writer.await_ack(get_writer().submit(chat_writer.StartTurn(
      chat_id=cid, run_token="rt-browser-fresh",
      user_msg={"role": "user", "content": "fresh question", "ts": 9},
    )))

  monkeypatch.setattr(chat_mod, "_close_browser_session", close)
  dispositions = []
  original_complete = chat_mod._complete_turn

  async def complete(**kwargs):
    result = await original_complete(**kwargs)
    dispositions.append(result)
    return result

  monkeypatch.setattr(chat_mod, "_complete_turn", complete)
  _run_real_chat(cid, run_token="rt-browser-old", run_gen=gen)
  _drain_actor()
  assert closes == [cid]
  assert dispositions == [chat_queue.TerminalDisposition.STALE_NO_ACTION]
  state = _load(cid)
  assert state["messages"][-1]["role"] == "user"
  assert state["messages"][-1]["content"] == "fresh question"
  assert state["running"]
  assert chat_mod.registry.is_alive(cid)


@pytest.mark.parametrize("stopped", [False, True])
def test_direct_run_cancellation_joins_browser_cleanup_before_successor(monkeypatch, stopped):
  """Cancellation outside provider completion still owns and joins teardown."""
  cid = "browser-cancel-run"
  events = []
  finished = []

  async def scenario():
    started, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    next_started = asyncio.Event()

    async def impl(*args, **kwargs):
      started.set()
      await asyncio.Event().wait()

    async def close(chat_id):
      assert chat_id == cid
      events.append("close-start")
      closing.set()
      await release.wait()
      events.append("close-end")

    monkeypatch.setattr(chat_mod, "_run_chat_impl", impl)
    monkeypatch.setattr(chat_mod, "_close_browser_session", close)
    async def finish(chat_id, run_token, **kwargs):
      finished.append((chat_id, run_token, kwargs["terminal_status"]))
    monkeypatch.setattr(chat_mod, "_finish_run_strict", finish)
    assert chat_mod.registry.mark_starting(cid)
    gen = chat_mod.current_run_generation(cid)
    owner = asyncio.create_task(chat_mod.run_chat(
      [], chat_id=cid, run_gen=gen, run_token="rt-browser-cancel",
    ))
    await asyncio.wait_for(started.wait(), 2)
    owner.cancel()
    await asyncio.wait_for(closing.wait(), 2)
    if stopped:
      chat_mod._clear_after_terminal_generation[cid] = gen
      chat_mod._clear_after_terminal_status[cid] = "stopped"
      chat_mod.bump_run_generation(cid)
      chat_mod.registry.discard_starting(cid)

    async def successor():
      async with chat_mod._browser_lifecycle_lock(cid):
        events.append("successor")
        next_started.set()

    next_task = asyncio.create_task(successor())
    owner.cancel()
    await asyncio.sleep(0)
    assert not next_started.is_set()
    assert not owner.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
      await asyncio.wait_for(owner, 2)
    await asyncio.wait_for(next_task, 2)

  asyncio.run(scenario())
  assert events == ["close-start", "close-end", "successor"]
  assert not chat_mod.registry.is_alive(cid)
  assert cid not in chat_mod._clear_after_terminal_generation
  assert cid not in chat_mod._clear_after_terminal_status
  assert finished == ([(cid, "rt-browser-cancel", "stopped")] if stopped else [])
