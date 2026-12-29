"""Durable per-run state tests.

`chat_runs` is the sole durable state: one row per turn keyed by run_token,
closed terminal on a clean turn end and marked interrupted by boot
reconciliation when a process died mid-turn.

These drive the REAL `get_writer()` actor (the conftest `fresh_db` fixture
starts one bound to the test DB) and the real `reconcile_interrupted_chats`, so
they cover the wired lifecycle + reconciliation maintenance, not a mock.
"""
from app import transcript_rows
from app.chat_writer import create_chat

from tests.goal_fixtures import goal_run as make_goal_run

import asyncio
from concurrent.futures import Future
from datetime import UTC, datetime, timedelta

import pytest

from app import chat as chat_mod
from app import models
from app.chat_writer import (
  AppendPending, Barrier, FinishRun, PromotePending, StartContinuation,
  StartContinuationAttached, StartContinuationBlocked, StartTurn,
  ReconcileStartupChat, RecordRunMetrics, alloc_run_token, get_writer,
)
from app.database import SessionLocal


def _seed_chat(chat_id, messages=None, pending=None):
  db = SessionLocal()
  try:
    chat = create_chat(
      id=chat_id, title="t",
      messages=messages if messages is not None else [],
      pending_messages=pending if pending is not None else [],
      session_id="sess", provider="claude",
    )
    db.add(chat)
    db.commit()
  finally:
    db.close()
  return chat_id


def _seed_run(run_id, chat_id, status="running", root_run_id=None):
  from datetime import UTC, datetime

  db = SessionLocal()
  try:
    db.add(make_goal_run(db,
      id=run_id, chat_id=chat_id, status=status, provider="claude",
      started_at=datetime.now(UTC), root_run_id=root_run_id,
    ))
    db.commit()
  finally:
    db.close()


def _runs(chat_id):
  """Return {run_id: (status, ended_is_set)} for a chat's run records."""
  db = SessionLocal()
  try:
    rows = (
      db.query(models.ChatRun)
      .filter(models.ChatRun.chat_id == chat_id)
      .all()
    )
    return {r.id: (r.status, r.ended_at is not None) for r in rows}
  finally:
    db.close()


def _active_status(chat_id):
  db = SessionLocal()
  try:
    from app.run_state import latest_run
    run = latest_run(db, chat_id)
    return (
      run.status
      if run is not None and run.status in models.NONTERMINAL_RUN_STATUSES
      else None
    )
  finally:
    db.close()


def _failure_activity(chat_id):
  db = SessionLocal()
  try:
    row = db.get(models.ChatFailureActivity, chat_id)
    if row is None:
      return None
    return {
      "run_id": row.run_id,
      "version": row.activity_version,
      "unseen": row.unseen,
    }
  finally:
    db.close()


def _goal_objective(chat_id):
  db = SessionLocal()
  try:
    from app.run_state import latest_run
    run = latest_run(db, chat_id)
    return run.goal_objective if run is not None else None
  finally:
    db.close()


def _drain():
  get_writer().submit(Barrier()).result(timeout=5)


def _start(chat_id, run_token):
  get_writer().submit(StartTurn(
    chat_id=chat_id, run_token=run_token,
    user_msg={"role": "user", "content": "hi", "ts": 1},
    title_source="hi", default_provider="claude",
  )).result(timeout=5)


# -- durable start --------------------------------------------------------
def test_start_turn_opens_a_running_run_record():
  _seed_chat("r1")
  _start("r1", "rt-1")
  _drain()
  runs = _runs("r1")
  assert runs == {"rt-1": ("running", False)}
  assert _active_status("r1") == "running"


def test_semantic_and_plain_continue_resume_a_paused_goal():
  _seed_chat("r-goal")
  get_writer().submit(StartTurn(
    chat_id="r-goal", run_token="rt-goal",
    user_msg={
      "role": "user", "content": "/goal finish the migration", "ts": 1,
    },
    title_source="goal", default_provider="codex",
  )).result(timeout=5)
  assert _goal_objective("r-goal") == "finish the migration"

  get_writer().submit(FinishRun(
    chat_id="r-goal",
    run_token="rt-goal",
    terminal_status="interrupted",
  )).result(timeout=5)
  get_writer().submit(StartTurn(
    chat_id="r-goal", run_token="rt-resume",
    user_msg={
      "role": "user", "content": "continue", "ts": 2,
      "kind": "continuation", "continuation_reason": "manual",
    },
    title_source="continue", default_provider="codex",
  )).result(timeout=5)
  assert _goal_objective("r-goal") == "finish the migration"

  get_writer().submit(FinishRun(
    chat_id="r-goal",
    run_token="rt-resume",
    terminal_status="interrupted",
  )).result(timeout=5)
  get_writer().submit(StartTurn(
    chat_id="r-goal", run_token="rt-plain-continue",
    user_msg={"role": "user", "content": "continue", "ts": 3},
    title_source="continue", default_provider="codex",
  )).result(timeout=5)
  assert _goal_objective("r-goal") == "finish the migration"


def test_completed_goal_does_not_leak_into_an_ordinary_later_run():
  _seed_chat("r-complete-goal")
  get_writer().submit(StartTurn(
    chat_id="r-complete-goal", run_token="rt-old-goal",
    user_msg={"role": "user", "content": "/goal old work", "ts": 1},
    title_source="goal", default_provider="codex",
  )).result(timeout=5)
  get_writer().submit(FinishRun(
    chat_id="r-complete-goal", run_token="rt-old-goal",
  )).result(timeout=5)
  get_writer().submit(StartTurn(
    chat_id="r-complete-goal", run_token="rt-ordinary",
    user_msg={"role": "user", "content": "what happened?", "ts": 2},
    title_source="ordinary", default_provider="codex",
  )).result(timeout=5)
  assert _goal_objective("r-complete-goal") is None


def test_same_root_continuation_attaches_without_a_second_transcript_row():
  _seed_chat("continuation-attach", messages=[{
    "role": "user",
    "content": "Start the controller.",
    "ts": 1,
    "viewport": {"width": 390, "height": 844},
    "timezone": "Etc/UTC",
  }])
  _seed_run(
    "continuation-root", "continuation-attach",
    status="completed", root_run_id="continuation-root",
  )

  def command():
    return StartContinuation(
      chat_id="continuation-attach",
      root_run_id="continuation-root",
      run_token="continuation-physical",
      content="Continue the controller.",
      cid="continuation-stable-cid",
      reason="controller_resume",
    )

  first = get_writer().submit(command()).result(timeout=5)
  attached = get_writer().submit(command()).result(timeout=5)

  assert isinstance(first, dict)
  assert isinstance(attached, StartContinuationAttached)
  with SessionLocal() as db:
    chat = db.get(models.Chat, "continuation-attach")
    assert [
      message.get("cid") for message in list(transcript_rows.history(chat))
      if message.get("cid") == "continuation-stable-cid"
    ] == ["continuation-stable-cid"]
    assert list(transcript_rows.history(chat))[-1]["viewport"] == {"width": 390, "height": 844}
    assert list(transcript_rows.history(chat))[-1]["timezone"] == "Etc/UTC"
    assert chat.live_assistant["id"] == "continuation-physical"
    assert chat.active_assistant_message_id == "continuation-physical"
    physical = db.get(models.ChatRun, "continuation-physical")
    assert physical.root_run_id == "continuation-root"


def test_continuation_recovers_only_its_exact_legacy_pending_row():
  _seed_chat("continuation-recovery")
  _seed_run(
    "recovery-root", "continuation-recovery",
    status="completed", root_run_id="recovery-root",
  )
  get_writer().submit(AppendPending(
    chat_id="continuation-recovery",
    run_token="",
    user_msg={
      "role": "user",
      "content": "Recover this exact continuation.",
      "ts": 10,
      "cid": "recovery-stable-cid",
      "kind": "continuation",
      "continuation_reason": "controller_resume",
    },
  )).result(timeout=5)

  started = get_writer().submit(StartContinuation(
    chat_id="continuation-recovery",
    root_run_id="recovery-root",
    run_token="recovery-physical",
    content="Recover this exact continuation.",
    cid="recovery-stable-cid",
    reason="controller_resume",
  )).result(timeout=5)

  assert isinstance(started, dict)
  with SessionLocal() as db:
    chat = db.get(models.Chat, "continuation-recovery")
    assert chat.pending_messages == []
    # The append is revision 1 and the continuation that consumed it 2.
    assert started["promoted"]["_pending_revision"] == chat.pending_revision == 2
    assert [
      message.get("cid") for message in list(transcript_rows.history(chat))
      if message.get("cid") == "recovery-stable-cid"
    ] == ["recovery-stable-cid"]
    assert db.get(models.ChatRun, "recovery-physical").root_run_id == "recovery-root"


def test_continuation_preserves_foreign_owner_pending_work():
  _seed_chat("continuation-foreign")
  _seed_run(
    "foreign-root", "continuation-foreign",
    status="completed", root_run_id="foreign-root",
  )
  get_writer().submit(AppendPending(
    chat_id="continuation-foreign",
    run_token="",
    user_msg={
      "role": "user",
      "content": "Owner queued this independently.",
      "ts": 10,
      "cid": "owner-pending-cid",
    },
  )).result(timeout=5)

  blocked = get_writer().submit(StartContinuation(
    chat_id="continuation-foreign",
    root_run_id="foreign-root",
    run_token="must-not-start",
    content="Continue the controller.",
    cid="foreign-check-cid",
    reason="controller_resume",
  )).result(timeout=5)

  assert isinstance(blocked, StartContinuationBlocked)
  assert blocked.reason == "foreign_pending"
  with SessionLocal() as db:
    chat = db.get(models.Chat, "continuation-foreign")
    assert [message["cid"] for message in chat.pending_messages] == [
      "owner-pending-cid"
    ]
    assert db.get(models.ChatRun, "must-not-start") is None


def test_stopped_goal_does_not_leak_into_a_later_question_answer():
  _seed_chat("r-stopped-goal")
  get_writer().submit(StartTurn(
    chat_id="r-stopped-goal", run_token="rt-stopped-goal",
    user_msg={
      "role": "user", "content": "/goal old work", "ts": 1,
    },
    title_source="goal", default_provider="codex",
  )).result(timeout=5)
  from app.chat_writer import PrepareChatStop
  get_writer().submit(PrepareChatStop(chat_id="r-stopped-goal", actor="owner")).result(timeout=5)
  get_writer().submit(FinishRun(
    chat_id="r-stopped-goal",
    run_token="rt-stopped-goal",
    terminal_status="stopped",
  )).result(timeout=5)
  get_writer().submit(StartTurn(
    chat_id="r-stopped-goal", run_token="rt-later-answer",
    user_msg={
      "role": "user",
      "content": "- Pick one: b",
      "kind": "continuation",
      "continuation_reason": "question_answer",
      "hidden": True,
      "ts": 2,
    },
    title_source="answer", default_provider="codex",
  )).result(timeout=5)
  assert _goal_objective("r-stopped-goal") is None


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_natural_owner_follow_up_reactivates_the_unfinished_goal(provider):
  chat_id = f"r-natural-goal-{provider}"
  _seed_chat(chat_id)
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id)
    chat.provider = provider
    db.add(make_goal_run(db,
      id=f"rt-paused-{provider}", root_run_id=f"rt-paused-{provider}",
      chat_id=chat_id, status="interrupted", provider=provider,
      goal_objective="Finish the review", goal_id=f"goal-{provider}",
      goal_plan_json={
        "tasks": [{"id": "prepare", "status": "running"}],
      },
    ))
    db.commit()

  get_writer().submit(StartTurn(
    chat_id=chat_id, run_token=f"rt-resumed-{provider}",
    user_msg={
      "role": "user", "content": "keep going please", "ts": 2,
    },
    title_source="keep going please", default_provider=provider,
  )).result(timeout=5)

  with SessionLocal() as db:
    resumed = db.get(models.ChatRun, f"rt-resumed-{provider}")
    assert resumed.status == "running"
    assert resumed.goal_objective == "Finish the review"
    assert resumed.goal_id == f"goal-{provider}"


# -- clean close ----------------------------------------------------------
def test_finish_run_completes_the_run_record():
  _seed_chat("r2")
  _start("r2", "rt-2")
  get_writer().submit(
    FinishRun(chat_id="r2", run_token="rt-2")
  ).result(timeout=5)
  _drain()
  runs = _runs("r2")
  assert runs["rt-2"] == ("completed", True)
  assert _active_status("r2") is None


def test_project_agent_completion_advances_recents_and_reconnect_cursor():
  old_activity = datetime.now(UTC) - timedelta(days=2)
  db = SessionLocal()
  try:
    db.add(models.Project(
      id="project-recency", name="Project recency", project_type="blank",
      root_path="projects/project-recency", template_snapshot_json={},
    ))
    db.add(create_chat(
      id="project-agent", title="Builder", messages=[], pending_messages=[],
      session_id="sess", provider="claude", project_id="project-recency",
      activity_at=old_activity,
    ))
    db.add(models.ProjectWorkClaim(
      id="agent-claim", project_id="project-recency",
      actor_key="agent:project-agent", actor_kind="agent",
      display_name="Builder", chat_id="project-agent", path="index.html",
      summary="Editing index.html", updated_at=datetime.now(UTC),
      expires_at=datetime.now(UTC) + timedelta(minutes=30),
    ))
    db.add(make_goal_run(db,
      id="project-run", chat_id="project-agent", status="running",
      provider="claude", started_at=datetime.now(UTC),
    ))
    db.commit()
  finally:
    db.close()

  get_writer().submit(FinishRun(
    chat_id="project-agent", run_token="project-run",
  )).result(timeout=5)
  _drain()

  db = SessionLocal()
  try:
    chat = db.get(models.Chat, "project-agent")
    assert chat.activity_at.replace(tzinfo=UTC) > old_activity
    change = db.query(models.ProjectChange).filter(
      models.ProjectChange.project_id == "project-recency",
    ).one()
    assert change.kind == "agent_run_completed"
    assert change.actor_key == "agent:project-agent"
    assert change.display_name == "Project agent"  # never the chat's title
    assert db.query(models.ProjectWorkClaim).filter(
      models.ProjectWorkClaim.project_id == "project-recency",
    ).count() == 0
  finally:
    db.close()


def test_finish_run_preserves_failed_outcome():
  """A provider-error turn closes durably as failed."""
  _seed_chat("r2-failed")
  _start("r2-failed", "rt-2-failed")
  get_writer().submit(FinishRun(
    chat_id="r2-failed",
    run_token="rt-2-failed",
    terminal_status="failed",
  )).result(timeout=5)
  _drain()
  assert _runs("r2-failed")["rt-2-failed"] == ("failed", True)
  assert _active_status("r2-failed") is None
  assert _failure_activity("r2-failed") == {
    "run_id": "rt-2-failed",
    "version": 1,
    "unseen": True,
  }


def test_failure_activity_is_idempotent_per_run_and_versions_new_failures():
  _seed_chat("r2-failure-version")
  _start("r2-failure-version", "rt-failure-1")
  command = FinishRun(
    chat_id="r2-failure-version",
    run_token="rt-failure-1",
    terminal_status="failed",
  )
  get_writer().submit(command).result(timeout=5)
  get_writer().submit(command).result(timeout=5)
  assert _failure_activity("r2-failure-version") == {
    "run_id": "rt-failure-1",
    "version": 1,
    "unseen": True,
  }

  _start("r2-failure-version", "rt-failure-2")
  get_writer().submit(FinishRun(
    chat_id="r2-failure-version",
    run_token="rt-failure-2",
    terminal_status="failed",
  )).result(timeout=5)
  assert _failure_activity("r2-failure-version") == {
    "run_id": "rt-failure-2",
    "version": 2,
    "unseen": True,
  }


def test_clean_and_deliberately_interrupted_runs_do_not_raise_failure_attention():
  _seed_chat("r2-neutral")
  _start("r2-neutral", "rt-complete")
  get_writer().submit(FinishRun(
    chat_id="r2-neutral", run_token="rt-complete",
  )).result(timeout=5)
  _start("r2-neutral", "rt-interrupted")
  get_writer().submit(FinishRun(
    chat_id="r2-neutral",
    run_token="rt-interrupted",
    terminal_status="interrupted",
  )).result(timeout=5)
  assert _failure_activity("r2-neutral") is None


def test_record_run_metrics_updates_exact_run_without_touching_transcript():
  _seed_chat("r-metrics", messages=[{
    "role": "user", "content": "keep me", "ts": 1,
  }])
  _seed_run("rt-metrics", "r-metrics")

  get_writer().submit(RecordRunMetrics(
    chat_id="r-metrics",
    run_token="rt-metrics",
    provider_session_id="provider-thread",
    cost_usd=0.125,
    usage={
      "provider": "codex",
      "input_tokens": 900,
      "output_tokens": 200,
      "cache_read_input_tokens": 500,
      "cache_creation_input_tokens": 0,
      "reasoning_output_tokens": 100,
      "total_tokens": 1_100,
      "model_context_window": 200_000,
    },
  )).result(timeout=5)

  db = SessionLocal()
  try:
    run = db.query(models.ChatRun).filter(
      models.ChatRun.id == "rt-metrics",
    ).one()
    chat = db.query(models.Chat).filter(models.Chat.id == "r-metrics").one()
    assert run.provider_session_id == "provider-thread"
    assert run.cost_usd == 0.125
    assert run.input_tokens == 900
    assert run.output_tokens == 200
    assert run.cache_read_input_tokens == 500
    assert run.reasoning_output_tokens == 100
    assert run.total_tokens == 1_100
    assert run.model_context_window == 200_000
    assert run.usage_json["provider"] == "codex"
    assert list(transcript_rows.history(chat)) == [{"role": "user", "content": "keep me", "ts": 1}]
  finally:
    db.close()


def test_helper_call_sum_persists_as_a_partial_lower_bound():
  """A hosted Claude helper's summed calls keep Claude's split on the durable
  run, and the chat summary labels them a lower bound, never complete."""
  from app.usage_metrics import (
    normalize_claude_helper_usage, summarize_chat_run_tokens,
  )

  _seed_chat("r-helper-usage")
  _seed_run("rt-helper-partial", "r-helper-usage")
  _seed_run("rt-helper-none", "r-helper-usage")
  usage = normalize_claude_helper_usage([
    {"input_tokens": 5, "output_tokens": 2, "cache_read_input_tokens": 40},
    {"input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 60},
  ], duration_ms=20)
  get_writer().submit(RecordRunMetrics(
    chat_id="r-helper-usage", run_token="rt-helper-partial",
    provider_session_id="claude-host:s:agent-1:toolu_1", cost_usd=None,
    usage=usage,
  )).result(timeout=5)

  db = SessionLocal()
  try:
    runs = db.query(models.ChatRun).filter(
      models.ChatRun.chat_id == "r-helper-usage",
    ).all()
    partial = next(run for run in runs if run.id == "rt-helper-partial")
    assert (partial.input_tokens, partial.output_tokens) == (108, 6)
    assert partial.cache_read_input_tokens == 100
    assert partial.total_tokens == 114
    summary = summarize_chat_run_tokens(runs)
  finally:
    db.close()
  assert summary["coverage"]["runs"] == 2
  assert summary["coverage"]["runs_with_usage"] == 1
  assert summary["coverage"]["runs_by_quality"]["partial"] == 1
  assert summary["coverage"]["runs_by_quality"]["missing"] == 1
  assert summary["coverage"]["runs_by_quality"]["final"] == 0
  assert summary["totals"]["total_tokens"] == 114


def test_record_run_metrics_keeps_session_identity_and_explicit_zero_cost(
  monkeypatch,
):
  commands = []

  class Writer:
    def submit(self, command):
      commands.append(command)
      ack = Future()
      ack.set_result(True)
      return ack

  monkeypatch.setattr(chat_mod, "get_writer", lambda: Writer())

  asyncio.run(chat_mod._record_run_metrics(
    chat_id="r-metrics",
    run_token="rt-session-only",
    provider_session_id="provider-thread",
    cost_usd=0,
    usage=None,
  ))
  asyncio.run(chat_mod._record_run_metrics(
    chat_id="r-metrics",
    run_token="rt-empty",
    provider_session_id=None,
    cost_usd=None,
    usage=None,
  ))

  assert len(commands) == 1
  assert commands[0].provider_session_id == "provider-thread"
  assert commands[0].cost_usd == 0
  assert commands[0].usage is None


# -- continuation handoff -------------------------------------------------
def test_promote_closes_prior_run_and_opens_the_continuation():
  _seed_chat("r3")
  _start("r3", "rt-3a")
  # Queue a follow-up, then promote it as the continuation under a new token.
  get_writer().submit(AppendPending(
    chat_id="r3", run_token="rt-3a",
    user_msg={"role": "user", "content": "next", "ts": 2},
  )).result(timeout=5)
  get_writer().submit(PromotePending(
    chat_id="r3", run_token="rt-3b", ending_run_token="rt-3a",
  )).result(timeout=5)
  _drain()
  runs = _runs("r3")
  # The prior run is closed completed; the continuation is the live record.
  assert runs["rt-3a"] == ("completed", True)
  assert runs["rt-3b"] == ("running", False)
  assert _active_status("r3") == "running"


def _statuses(chat_id):
  with SessionLocal() as db:
    return {
      run.id: (run.status, run.end_reason)
      for run in db.query(models.ChatRun).filter(
        models.ChatRun.chat_id == chat_id,
      ).all()
    }


def _seed_parked_run(run_id, chat_id):
  from datetime import UTC, datetime, timedelta

  with SessionLocal() as db:
    db.add(models.ChatRun(
      id=run_id, chat_id=chat_id, status="parked", provider="claude",
      started_at=datetime.now(UTC) - timedelta(minutes=5),
      parked_until=datetime.now(UTC) + timedelta(hours=1),
      park_reason="rate_limit",
    ))
    db.commit()


def test_promotion_with_no_ending_turn_records_an_open_run_as_superseded():
  """A queued message promoted while a parked run is still open (the idle
  queue sweep, a send's stale-queue drain) replaces that run. No turn ended
  here, so the run did not complete: it is superseded, as StartTurn records."""
  _seed_chat("r3-parked", pending=[
    {"role": "user", "content": "next", "ts": 2, "cid": "next-cid"},
  ])
  _seed_parked_run("rt-3-parked", "r3-parked")

  get_writer().submit(PromotePending(
    chat_id="r3-parked", run_token="rt-3-next",
  )).result(timeout=5)
  _drain()

  runs = _statuses("r3-parked")
  assert runs["rt-3-parked"] == ("interrupted", "superseded")
  assert runs["rt-3-next"] == ("running", None)


@pytest.mark.parametrize("ending_status", ["completed", "failed"])
def test_turn_end_handoff_closes_only_the_ending_run_with_its_outcome(ending_status):
  """The ending turn's outcome belongs to its exact run. Another run still
  open behind it did not end that way and is recorded as superseded."""
  cid = f"r3-exact-{ending_status}"
  _seed_chat(cid)
  _seed_parked_run(f"rt-stray-{ending_status}", cid)
  _start(cid, f"rt-ending-{ending_status}")
  # StartTurn already superseded the parked row; reopen it as the leftover a
  # dropped close would leave beside the live turn.
  with SessionLocal() as db:
    stray = db.get(models.ChatRun, f"rt-stray-{ending_status}")
    stray.status, stray.end_reason, stray.ended_at = "running", None, None
    db.commit()
  get_writer().submit(AppendPending(
    chat_id=cid, run_token=f"rt-ending-{ending_status}",
    user_msg={"role": "user", "content": "next", "ts": 2},
  )).result(timeout=5)

  get_writer().submit(PromotePending(
    chat_id=cid, run_token=f"rt-next-{ending_status}",
    ending_status=ending_status,
    ending_run_token=f"rt-ending-{ending_status}",
  )).result(timeout=5)
  _drain()

  runs = _statuses(cid)
  assert runs[f"rt-ending-{ending_status}"] == (ending_status, None)
  assert runs[f"rt-stray-{ending_status}"] == ("interrupted", "superseded")
  assert runs[f"rt-next-{ending_status}"] == ("running", None)


def test_error_handoff_marks_prior_run_failed_before_continuation():
  """Queued work may continue after a provider error, but that continuation
  must not rewrite the failed turn's observability row as successful."""
  _seed_chat("r3-failed")
  _start("r3-failed", "rt-3-failed-a")
  get_writer().submit(AppendPending(
    chat_id="r3-failed", run_token="rt-3-failed-a",
    user_msg={"role": "user", "content": "next", "ts": 2},
  )).result(timeout=5)
  get_writer().submit(PromotePending(
    chat_id="r3-failed",
    run_token="rt-3-failed-b",
    ending_status="failed",
    ending_run_token="rt-3-failed-a",
  )).result(timeout=5)
  _drain()
  runs = _runs("r3-failed")
  assert runs["rt-3-failed-a"] == ("failed", True)
  assert runs["rt-3-failed-b"] == ("running", False)
  assert _active_status("r3-failed") == "running"
  assert _failure_activity("r3-failed") == {
    "run_id": "rt-3-failed-a",
    "version": 1,
    "unseen": True,
  }


# -- identity-keyed dying-run clear ---------------------------------------
def test_dying_run_finish_closes_own_record_but_keeps_successor():
  """A dying run's late finish must not touch its durable successor."""
  _seed_chat("r4")
  _start("r4", "rt-4a")
  _start("r4", "rt-4b")          # fresh turn supersedes: rt-4a → interrupted
  # The dying rt-4a now issues its late finish.
  get_writer().submit(
    FinishRun(chat_id="r4", run_token="rt-4a")
  ).result(timeout=5)
  _drain()
  runs = _runs("r4")
  assert runs["rt-4a"][0] == "interrupted"  # superseded by the fresh start
  assert runs["rt-4b"] == ("running", False)  # successor untouched
  assert _active_status("r4") == "running"


# -- tokenless clear closes everything still running ----------------------
def test_tokenless_clear_closes_all_running_records():
  _seed_chat("r5")
  _start("r5", "rt-5")
  # A tokenless clear (Stop with no live handle / reconciliation handoff)
  # takes the chat idle and closes every still-running record.
  get_writer().submit(
    FinishRun(chat_id="r5", run_token="")
  ).result(timeout=5)
  _drain()
  assert _runs("r5")["rt-5"] == ("completed", True)
  assert _active_status("r5") is None


# -- reconciliation maintains the record ----------------------------------
def test_reconcile_marks_interrupted_run_record():
  """A running durable row with no live registry entry is reconciled."""
  _seed_chat(
    "r6", messages=[{"role": "user", "content": "hi", "ts": 1}],
  )
  _seed_run("rt-6", "r6", status="running")
  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()
  assert "r6" in reconciled
  assert _runs("r6")["rt-6"][0] == "interrupted"
  assert _active_status("r6") is None


def test_startup_reconciliation_marks_unplanned_loss_but_not_planned_restart():
  recovered_at = datetime.now(UTC)
  _seed_chat("r6-unplanned", messages=[{
    "role": "user", "content": "keep going", "ts": 1,
  }])
  _seed_run("rt-unplanned", "r6-unplanned")
  get_writer().submit(ReconcileStartupChat(
    chat_id="r6-unplanned",
    messages=[{"role": "user", "content": "keep going", "ts": 1}],
    running_run_ids=("rt-unplanned",),
    recovered_at=recovered_at,
  )).result(timeout=5)
  assert _runs("r6-unplanned")["rt-unplanned"] == ("interrupted", True)
  db = SessionLocal()
  try:
    latest = db.query(models.ChatRunUpdate).filter_by(
      chat_run_id="rt-unplanned",
    ).order_by(models.ChatRunUpdate.id.desc()).first()
    assert latest.status == "interrupted"
  finally:
    db.close()
  assert _failure_activity("r6-unplanned") == {
    "run_id": "rt-unplanned",
    "version": 1,
    "unseen": True,
  }

  _seed_chat("r6-restart", messages=[{
    "role": "user", "content": "restart safely", "ts": 1,
  }])
  _seed_run("rt-restart", "r6-restart")
  get_writer().submit(ReconcileStartupChat(
    chat_id="r6-restart",
    messages=[{"role": "user", "content": "restart safely", "ts": 1}],
    running_run_ids=("rt-restart",),
    restart_run_id="rt-restart",
    recovered_at=recovered_at,
  )).result(timeout=5)
  assert _runs("r6-restart")["rt-restart"] == ("parked", False)
  db = SessionLocal()
  try:
    latest = db.query(models.ChatRunUpdate).filter_by(
      chat_run_id="rt-restart",
    ).order_by(models.ChatRunUpdate.id.desc()).first()
    assert latest.status == "parked"
  finally:
    db.close()
  assert _failure_activity("r6-restart") is None


def test_reconcile_uses_running_row_as_the_recovery_authority():
  """A running ChatRun is sufficient durable evidence for transcript repair."""
  _seed_chat(
    "r7", messages=[{"role": "user", "content": "hi", "ts": 1}],
  )
  _seed_run("rt-7", "r7", status="running")
  db = SessionLocal()
  try:
    reconciled = chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()
  assert "r7" in reconciled
  assert _runs("r7")["rt-7"][0] == "interrupted"
  db = SessionLocal()
  try:
    chat = db.query(models.Chat).filter(models.Chat.id == "r7").first()
    assert [message["role"] for message in list(transcript_rows.history(chat))] == [
      "user", "assistant",
    ]
  finally:
    db.close()


# -- restart-stable run-token identity (PK-reuse regression) --------------
def test_run_token_is_restart_stable_and_unique():
  """The run_token IS the chat_runs PK, so it must never be reissued — a
  process-local counter resets to rt-1 on restart and collides with surviving
  terminal rows. Random hex tokens are unique and not a small reusable int."""
  tokens = {alloc_run_token() for _ in range(2000)}
  assert len(tokens) == 2000, "tokens must be unique (no reuse)"
  sample = next(iter(tokens))
  assert sample.startswith("rt-")
  assert sample not in {"rt-1", "rt-2", "rt-3"}, "must not be a small counter"


def test_start_turn_coexists_with_surviving_terminal_run_records():
  """Post-restart realism: a chat carries terminal run records from a prior
  process incarnation. A fresh turn's restart-stable token lets StartTurn open
  a NEW running record alongside them with no chat_runs PK collision — the
  regression a per-process counter caused (reissued rt-1 → IntegrityError →
  the turn silently failed to start)."""
  _seed_chat("rr")
  _seed_run("rt-1", "rr", status="completed")    # a surviving prior-process PK
  _seed_run("rt-2", "rr", status="interrupted")
  token = alloc_run_token()
  get_writer().submit(StartTurn(
    chat_id="rr", run_token=token,
    user_msg={"role": "user", "content": "hi", "ts": 1},
    title_source="hi", default_provider="claude",
  )).result(timeout=5)
  _drain()
  runs = _runs("rr")
  assert runs[token] == ("running", False), "fresh turn opened, no PK collision"
  assert _active_status("rr") == "running"


# -- orphan sweep must not touch a live chat ------------------------------
def test_orphan_sweep_skips_a_live_chat():
  """The boot orphan sweep closes a dead chat's lingering running record but
  must NOT touch a chat the registry reports alive (the is_alive `continue`)."""
  _seed_chat("dead")
  _seed_run("rt-dead", "dead", status="running")
  _seed_chat("live")
  _seed_run("rt-live", "live", status="running")
  chat_mod.registry.mark_starting("live")  # live chat is mid-spawn
  db = SessionLocal()
  try:
    chat_mod.reconcile_interrupted_chats(db)
  finally:
    db.close()
  try:
    assert _runs("dead")["rt-dead"][0] == "interrupted"
    assert _runs("live")["rt-live"][0] == "running", "live chat untouched"
  finally:
    chat_mod.registry.discard_starting("live")


def test_controller_continuation_preserves_exact_content_and_replay_contract():
  """Coordinator payloads are not physical recovery prompts to replace."""
  _seed_chat("controller-exact")
  _seed_run("controller-root", "controller-exact", status="completed")
  content = "Reconcile the exact controller checkpoint and its supplied evidence."
  result = get_writer().submit(StartContinuation(
    chat_id="controller-exact", run_token="controller-next",
    root_run_id="controller-root", content=content, cid="controller-control",
    reason="controller_resume", source_work_id="controller-proof",
  )).result(timeout=5)
  assert result["history"][-1].content == content
  with SessionLocal() as db:
    chat = db.get(models.Chat, "controller-exact")
    assert list(transcript_rows.history(chat))[-1]["content"] == content
    assert list(transcript_rows.history(chat))[-1]["source_work_id"] == "controller-proof"
    run = db.get(models.ChatRun, "controller-next")
    assert run.continuation_json is None
    assert run.root_run_id == "controller-root"


def test_physical_recovery_replays_device_context_without_synthetic_history():
  from app.chat_writer import recover_start_continuation

  messages = [{
    "role": "user", "content": "owner work", "cid": "owner", "ts": 1,
    "viewport": {"width": 390, "height": 844}, "timezone": "Etc/UTC",
  }]
  _seed_chat("recovery-context", messages=messages)
  _seed_run("recovery-park", "recovery-context", status="resume_pending")
  result = get_writer().submit(StartContinuation(
    chat_id="recovery-context", root_run_id="recovery-park",
    run_token="recovery-next", cid="recovery-control", content="continue",
    reason="restart", supersedes_run_token="recovery-park",
  )).result(timeout=5)
  with SessionLocal() as db:
    chat = db.get(models.Chat, "recovery-context")
    run = db.get(models.ChatRun, "recovery-next")
    replay = recover_start_continuation(
      db, chat, run, continuation_id="recovery-control", content="continue",
      reason="restart", supersedes_run_token="recovery-park",
    )
    assert list(transcript_rows.history(chat)) == messages
    assert replay is not None
    assert replay["promoted"]["viewport"] == result["promoted"]["viewport"]
    assert replay["promoted"]["timezone"] == result["promoted"]["timezone"]
    assert replay["history"] == result["history"]
    assert replay["promoted"]["_messages"] == []
    assert run.continuation_json == {
      "reason": "restart", "control_id": "recovery-control",
      "supersedes_run_token": "recovery-park",
    }


def test_a_hosted_helpers_cost_lands_after_its_turn_marked_as_an_estimate():
  """The host reports a helper's cost after the turn's own metrics: it lands
  on the same run, marked an estimate, and a compatible provider's engine
  price is never kept."""
  import concurrent.futures
  from app.chat import _record_host_cost
  from app.usage_metrics import cost_is_estimate, normalize_claude_helper_usage

  class Claude:
    def measured_run_accounting(self, cost, usage):
      return cost, usage

  class Compatible:
    def measured_run_accounting(self, cost, usage):
      return None, usage

  _seed_chat("r-host-cost")
  usage = normalize_claude_helper_usage([_helper_call()], duration_ms=5)
  for run_id, provider in (("rt-hosted", Claude()), ("rt-compat", Compatible())):
    _seed_run(run_id, "r-host-cost")
    get_writer().submit(RecordRunMetrics(
      chat_id="r-host-cost", run_token=run_id, provider_session_id=None,
      cost_usd=None, usage=usage,
    )).result(timeout=5)
    report = concurrent.futures.Future()
    report.set_result(0.25)
    _record_host_cost(provider, "r-host-cost", run_id, usage, report)
  get_writer().submit(RecordRunMetrics(
    chat_id="r-host-cost", run_token="rt-compat", provider_session_id=None,
  )).result(timeout=5)  # drains the writer behind the reports

  db = SessionLocal()
  try:
    runs = {run.id: run for run in db.query(models.ChatRun).filter(
      models.ChatRun.chat_id == "r-host-cost").all()}
    hosted = runs["rt-hosted"]
    assert (hosted.cost_usd, cost_is_estimate(hosted.usage_json)) == (0.25, True)
    assert hosted.input_tokens == usage["input_tokens"]
    assert runs["rt-compat"].cost_usd is None
  finally:
    db.close()


def _helper_call():
  return {"input_tokens": 5, "output_tokens": 2, "cache_read_input_tokens": 40}
