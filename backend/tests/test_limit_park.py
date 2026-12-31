"""Durable continuation (design §2.4): parse/drain → park → sweep → resume.

Locks in the contracts of the limit-park feature:

  (a) Reset-time parsing is lenient: structured value → text parse →
      30-minute fallback, clamped, and it NEVER raises.
  (b) A limit kill PARKS the run row (parked_until + park_reason) and
      clears the per-chat marker; ownership is identity-keyed like
      FinishRun (a superseded run never parks onto a fresh marker).
  (c) Latest-run-wins: the park probe honors a park only while the chat's
      newest run row is the parked one, and a fresh StartTurn closes a stale
      park (no orphaned notify/auto-resume).
  (d) The reset sweep makes at most one notification attempt per park, keeps
      an opted park
      retryable until its continuation starts, skips future parks, stands down
      while draining, and resolves deleted chats silently.
  (e) Auto-resume is policy-controlled (off = notify only). Provider-limit
      retries ignore unrelated live work and launch with a short stagger,
      while an accepted planned restart relaunches the exact previously-live
      set in prompt batches that do not wait for earlier turns to finish. Each
      resumed turn continues its interrupted input; preserved follow-ups wait
      until that turn normally finishes.
  (f) The parks are observable: /api/debug/status lists parked runs.
  (g) A planned restart reuses the same exact-run state with a due-now time;
      crashes, unanswered questions, and app-owned work stay manual.
"""
from app.chat_writer import create_chat

from tests.goal_fixtures import goal_run as make_goal_run, persist_goal_fixture

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app import agent_admission, agent_gateway
from app import chat as chat_mod
from app import models
from app.chat_writer import (
  Barrier,
  FinishRun,
  ParkRun,
  PostponeResourcePark,
  PrepareAutoResume,
  PrepareRestartIntents,
  PromotePending,
  ResolvePark,
  StartTurn,
  _tail_open_question_id,
  get_writer,
)
from app.database import SessionLocal
from app.chat_transcript import materialized_messages
from app.resource_pressure import assess_resource_pressure
from app.runner_registry import RunnerKind, registry


NOW = datetime(2026, 7, 10, 22, 0, 0)


def _async_notify(callback):
  async def wrapped(*args, **kwargs):
    return callback(*args, **kwargs)

  return wrapped


class _Sink:
  def __init__(self):
    self.events = []

  def publish(self, event):
    self.events.append(event)


class _Handle:
  def __init__(self, chat_id: str):
    self.chat_id = chat_id
    self.kind = RunnerKind.CLAUDE_SDK

  async def stop(self, timeout: float = 2.0) -> bool:
    del timeout
    registry.unregister(self.chat_id, self.kind)
    return True


def _drain_writer():
  get_writer().submit(Barrier()).result(timeout=5)


def _seed_chat(
  chat_id: str, *, pending=None, deleted=False,
  auto_resume=False, auto_restart=True, messages=None,
):
  db = SessionLocal()
  try:
    db.add(create_chat(
      id=chat_id,
      title="t",
      messages=(
        messages
        if messages is not None
        else [{"role": "user", "content": "do work", "ts": 1}]
      ),
      pending_messages=pending or [],
      session_id="sess",
      provider="claude",
      auto_resume_on_limit=auto_resume,
      auto_resume_on_restart=auto_restart,
      deleted_at=(
        datetime.now(UTC).replace(tzinfo=None) if deleted else None
      ),
    ))
    db.commit()
  finally:
    db.close()


def _seed_run(chat_id: str, token: str, *, status="running",
              parked_until=None, park_reason=None, started_offset=0,
              initiated_by_app_id=None, restart_nonce=None):
  db = SessionLocal()
  try:
    db.add(make_goal_run(db,
      id=token,
      chat_id=chat_id,
      status=status,
      provider="claude",
      initiated_by_app_id=initiated_by_app_id,
      started_at=(
        datetime.now(UTC).replace(tzinfo=None)
        + timedelta(seconds=started_offset)
      ),
      parked_until=parked_until,
      park_reason=park_reason,
      restart_nonce=restart_nonce,
    ))
    db.commit()
  finally:
    db.close()


def _run_row(token: str):
  db = SessionLocal()
  try:
    run = db.query(models.ChatRun).filter(models.ChatRun.id == token).first()
    if run is None:
      return None
    return {
      "status": run.status,
      "parked_until": run.parked_until,
      "park_reason": run.park_reason,
      "restart_nonce": run.restart_nonce,
      "ended_at": run.ended_at,
      "initiated_by_app_id": run.initiated_by_app_id,
      "continuation": run.continuation_json,
    }
  finally:
    db.close()


def _chat_row(chat_id: str):
  db = SessionLocal()
  try:
    row = db.query(models.Chat).filter(models.Chat.id == chat_id).first()
    from app.run_state import has_running_run
    return {
      "running_status": "running" if has_running_run(db, chat_id) else None,
      "messages": list(materialized_messages(row)),
      "pending": list(row.pending_messages or []),
    }
  finally:
    db.close()


# -- (a) reset-time parsing ----------------------------------------------------

def test_park_fields_structured_datetime_aware():
  aware = datetime(2026, 7, 11, 1, 40, tzinfo=UTC)
  timing = chat_mod._limit_park_fields(
    {"rate_limit_resets_at": aware}, "usage limit reached", now=NOW,
  )
  assert timing.check_at == datetime(2026, 7, 11, 1, 40)
  assert timing.reason == "usage_limit"
  assert timing.resets_at == datetime(2026, 7, 11, 1, 40)


def test_park_fields_structured_epoch_seconds():
  epoch = int(datetime(2026, 7, 11, 1, 40, tzinfo=UTC).timestamp())
  timing = chat_mod._limit_park_fields(
    {"rate_limit_resets_at": epoch}, None, now=NOW,
  )
  assert timing.check_at == datetime(2026, 7, 11, 1, 40)


def test_park_fields_structured_iso_string():
  timing = chat_mod._limit_park_fields(
    {"rate_limit_resets_at": "2026-07-11T01:40:00Z"}, None, now=NOW,
  )
  assert timing.check_at == datetime(2026, 7, 11, 1, 40)


def test_park_fields_text_clock_rolls_to_next_occurrence():
  # 1:40am has already passed at NOW (22:00), so the park rolls to tomorrow.
  timing = chat_mod._limit_park_fields(
    {}, "You've hit your weekly limit · resets 1:40am", now=NOW,
  )
  assert timing.check_at == datetime(2026, 7, 11, 1, 40)
  assert timing.reason == "usage_limit"


def test_park_fields_text_dated_clock_keeps_the_date():
  # Reading only the clock would schedule tomorrow instead of the dated reset.
  now = datetime(2031, 3, 4, 8)
  timing = chat_mod._limit_park_fields(
    {}, "Usage limit reached. Try again at Mar 9th, 2031 6:25 AM.",
    now=now,
  )
  assert timing.check_at == datetime(2031, 3, 9, 6, 25)
  assert timing.reason == "usage_limit"


def test_park_fields_text_dated_clock_without_year_rolls_forward():
  now = datetime(2031, 3, 4, 8)
  timing = chat_mod._limit_park_fields(
    {}, "Usage limit reached. Resets Mar 7 9:15 am", now=now,
  )
  assert timing.check_at == datetime(2031, 3, 7, 9, 15)


@pytest.mark.parametrize("text", [
  "You've hit your 5-hour limit · resets 2:30pm (UTC)",
  "You've hit your Opus limit · resets 3pm",
  "You've hit your limit · resets 5pm",
])
def test_park_fields_label_every_hit_your_limit_wording_a_usage_limit(text):
  # Only a usage-limit park can be retried after a manual reset.
  assert chat_mod._limit_park_fields({}, text, now=NOW).reason == "usage_limit"


def test_park_fields_text_relative_duration():
  timing = chat_mod._limit_park_fields(
    {}, "Server is temporarily limiting requests. Try again in 30 minutes.",
    now=NOW,
  )
  assert timing.check_at == NOW + timedelta(minutes=30)
  assert timing.reason == "rate_limit"


def test_park_fields_text_iso_timestamp():
  timing = chat_mod._limit_park_fields(
    {}, "Rate limited. Resets at 2026-07-11T01:40:00Z.", now=NOW,
  )
  assert timing.check_at == datetime(2026, 7, 11, 1, 40)


def test_park_fields_fallback_on_unparseable_text():
  timing = chat_mod._limit_park_fields(
    {}, "429 too many requests", now=NOW,
  )
  assert timing.check_at == NOW + chat_mod.PARK_FALLBACK_DELAY
  assert timing.reason == "rate_limit"
  assert timing.resets_at is None


def test_park_fields_clamps_past_reset_to_min_delay():
  past = datetime(2026, 7, 10, 1, 0, tzinfo=UTC)
  timing = chat_mod._limit_park_fields(
    {"rate_limit_resets_at": past}, None, now=NOW,
  )
  assert timing.check_at == NOW + timedelta(seconds=60)
  assert timing.resets_at == past.replace(tzinfo=None)


def test_park_fields_clamps_absurd_future_and_never_raises():
  timing = chat_mod._limit_park_fields(
    {"rate_limit_resets_at": "9999-01-01T00:00:00Z"}, None, now=NOW,
  )
  assert timing.check_at == NOW + timedelta(days=7)
  assert timing.resets_at == datetime(9999, 1, 1)
  # A hostile structured value must degrade to the fallback, not raise.
  timing = chat_mod._limit_park_fields(
    {"rate_limit_resets_at": object()}, None, now=NOW,
  )
  assert timing.check_at == NOW + chat_mod.PARK_FALLBACK_DELAY
  assert timing.reason == "rate_limit"
  assert timing.resets_at is None


def test_monthly_reset_is_not_replaced_by_the_seven_day_check():
  now = datetime(2032, 2, 3, 9, 47)
  timing = chat_mod._limit_park_fields(
    {}, "Usage limit reached. Try again at Mar 16th, 2032 10:26 AM.", now=now,
  )
  assert timing.resets_at == datetime(2032, 3, 16, 10, 26)
  assert timing.check_at == now + timedelta(days=7)


def test_structured_reset_wins_without_losing_its_timezone_or_date():
  timing = chat_mod._limit_park_fields(
    {"rate_limit_resets_at": "2026-08-10T09:00:00+02:00"},
    "Usage limit; resets in 1 hour", now=NOW,
  )
  assert timing.resets_at == datetime(2026, 8, 10, 7)
  assert timing.check_at == NOW + timedelta(days=7)


def test_park_exit_keeps_long_reset_and_check_as_distinct_utc_facts():
  sink = _Sink()
  kwargs = chat_mod._park_exit(
    sink, {"api_error_status": 429, "rate_limit_resets_at": "2099-05-08T12:34:00Z"},
    "Usage limit reached", provider_id="codex",
  )
  pause = sink.events[-1]["pause"]
  assert pause["resets_at"] == "2099-05-08T12:34:00+00:00"
  assert pause["check_at"] == kwargs["parked_until"].replace(tzinfo=UTC).isoformat()
  assert kwargs["parked_until"] <= datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7)


@pytest.mark.parametrize("reason", ["memory", "storage", "model_capacity", "rate_limit"])
def test_check_only_park_does_not_invent_a_provider_reset(reason):
  pause = chat_mod._park_event("waiting", NOW, reason)["pause"]
  assert pause["check_at"] == NOW.replace(tzinfo=UTC).isoformat()
  assert "resets_at" not in pause


def test_park_note_records_when_the_wait_began():
  # The card's retry bar starts at the park, not at the reply's admission:
  # a long reply followed by a short wait must not open the bar nearly full.
  before = datetime.now(UTC)
  pause = chat_mod._park_event("waiting", NOW, "usage_limit")["pause"]
  parked_at = datetime.fromisoformat(pause["parked_at"])
  assert parked_at.tzinfo is not None
  assert before <= parked_at <= datetime.now(UTC)


def test_unknown_limit_reset_stays_unknown_with_fallback_retry():
  sink = _Sink()
  kwargs = chat_mod._park_exit(sink, {"api_error_status": 429}, None)
  assert kwargs["parked"] is True
  assert "check_at" in sink.events[-1]["pause"]
  assert "resets_at" not in sink.events[-1]["pause"]


# -- the shared exit classifier ------------------------------------------------

def test_park_exit_publishes_enriched_event_and_kwargs():
  sink = _Sink()
  kwargs = chat_mod._park_exit(
    sink,
    {"api_error_status": 429,
     "error": "You've hit your weekly limit · resets 1:40am"},
    "You've hit your weekly limit · resets 1:40am",
  )
  assert kwargs["parked"] is True
  assert isinstance(kwargs["parked_until"], datetime)
  event = sink.events[-1]
  assert event["type"] == "error"
  assert event["resumable"] is True
  # The block carries ONE pause descriptor; the DB kwargs keep the raw fields.
  # Explicit-UTC ISO so the client's Date() renders the right local time.
  assert event["pause"]["resets_at"].endswith("+00:00")
  assert event["pause"]["kind"] == kwargs["park_reason"]


def test_park_exit_saves_a_five_hour_limit_as_a_usage_limit_park():
  sink = _Sink()
  text = "You've hit your 5-hour limit · resets 2:30pm (UTC)"
  kwargs = chat_mod._park_exit(sink, {"api_error_status": 429}, text)
  assert kwargs["park_reason"] == "usage_limit"


def test_park_exit_non_limit_error_stays_plain():
  sink = _Sink()
  kwargs = chat_mod._park_exit(sink, {"error": "syntax error"}, "syntax error")
  assert kwargs == {"parked": False}
  assert sink.events[-1] == {"type": "error", "message": "syntax error"}


@pytest.mark.parametrize("error", [
  "quota exceeded",
  "model overloaded, try again",
  "You've hit your weekly limit · resets 1:40am",
])
def test_park_exit_parks_on_shared_usage_limit_kind(error):
  sink = _Sink()
  assert chat_mod._park_exit(sink, {"error": error}, error)["parked"] is True


@pytest.mark.parametrize("error", [
  # Out of credits does not reset by itself, even when it mentions a quota.
  "insufficient_quota: You exceeded your current quota",
  "Credit balance is too low",
  # A request id that happens to contain 429 is not a rate limit.
  "request id req_14290 failed",
])
def test_park_exit_does_not_park_non_limits(error):
  sink = _Sink()
  assert chat_mod._park_exit(sink, {"error": error}, error) == {"parked": False}
  assert sink.events[-1] == {"type": "error", "message": error}


@pytest.mark.parametrize("error", [
  "payload too large",
  "unexpected status 413 Payload Too Large",
  "context_length_exceeded",
  "request_body_too_large",
])
def test_park_exit_treats_shared_size_refusals_as_oversized(error):
  sink = _Sink()
  kwargs = chat_mod._park_exit(sink, {"error": error}, error)
  assert kwargs == {"parked": False, "oversized": True}
  assert "too large to send" in sink.events[-1]["message"]


@pytest.mark.parametrize("runner_result", [
  None,
  {},
  # Codex may first report the depleted credits as a reached rate limit.
  {"api_error_status": 429, "rate_limit_resets_at": "2099-05-08T12:34:00Z"},
])
def test_exhausted_workspace_credits_is_a_manual_credits_pause(runner_result):
  text = "Your workspace is out of credits. Add credits to continue."
  sink = _Sink()
  kwargs = chat_mod._park_exit(sink, runner_result, text, provider_id="codex")
  assert kwargs == {"parked": False}
  assert sink.events[-1] == {
    "type": "error",
    "message": text,
    "resumable": True,
    "pause": {"kind": "credits", "provider": "codex"},
  }


def test_structured_credits_flag_pauses_whatever_the_wording():
  # The workspace-member variant and the runner's fallback wording carry no
  # exact sentence; the runner's structured flag still makes it a credits pause.
  text = "Codex usage limit reached."
  sink = _Sink()
  result = {"api_error_status": 429, "credits_depleted": True}
  assert chat_mod._park_exit(sink, result, text, provider_id="codex") == {
    "parked": False,
  }
  assert sink.events[-1]["pause"] == {"kind": "credits", "provider": "codex"}


def test_other_credit_failures_stay_plain_errors():
  text = "Payment failed: card declined. Add credits to continue."
  sink = _Sink()
  assert chat_mod._park_exit(sink, {}, text) == {"parked": False}
  assert sink.events[-1] == {"type": "error", "message": text}


def test_model_capacity_parks_for_a_short_automatic_retry():
  sink = _Sink()
  kwargs = chat_mod._park_exit(
    sink,
    {"error": "Selected model is at capacity. Please try a different model."},
    "Selected model is at capacity. Please try a different model.",
  )
  assert kwargs["parked"] is True
  assert kwargs["park_reason"] == "model_capacity"
  assert kwargs["parked_until"] > datetime.now(UTC).replace(tzinfo=None)
  assert sink.events[-1]["pause"]["kind"] == "model_capacity"


def test_generic_capacity_error_is_not_misclassified_as_a_busy_model():
  sink = _Sink()
  kwargs = chat_mod._park_exit(sink, {"error": "capacity"}, "capacity")
  assert kwargs == {"parked": False}
  assert sink.events[-1] == {"type": "error", "message": "capacity"}


def test_park_exit_resume_incomplete_publishes_calm_resumable_note():
  """A steer-interrupted turn (error defused to None, resume_incomplete set)
  publishes a calm, resumable "Paused" note — never a red error block."""
  sink = _Sink()
  kwargs = chat_mod._park_exit(
    sink,
    {"error": None, "terminal_status": "interrupted", "resume_incomplete": True},
    None,
  )
  assert kwargs == {"parked": False}
  note = sink.events[-1]
  assert note["type"] == "error"
  assert note["resumable"] is True
  # A `pause` descriptor makes the card render in the calm "Paused" family, not
  # the danger-red error styling; the kind is distinct from a restart pause.
  assert note["pause"]["kind"] == "interrupted"
  assert "resets_at" not in note["pause"]
  assert "Resume" in note["message"]


def test_park_exit_bare_429_synthesizes_the_card_block():
  """A 429 terminal with NO error text still persists a parked card block."""
  sink = _Sink()
  kwargs = chat_mod._park_exit(sink, {"api_error_status": 429}, None)
  assert kwargs["parked"] is True
  assert sink.events and sink.events[-1]["type"] == "error"
  assert sink.events[-1]["message"]


# -- (b) the ParkRun / ResolvePark actor commands ------------------------------

def test_park_run_parks_row_and_clears_marker():
  cid = "park-basic"
  _seed_chat(cid)
  _seed_run(cid, "rt-park-basic")
  until = datetime(2026, 7, 11, 1, 40)

  get_writer().submit(ParkRun(
    chat_id=cid, run_token="rt-park-basic",
    parked_until=until, park_reason="usage_limit",
  )).result(timeout=5)

  row = _run_row("rt-park-basic")
  assert row["status"] == "parked"
  assert row["parked_until"] == until
  assert row["park_reason"] == "usage_limit"
  assert row["ended_at"] is not None
  # The per-chat marker is cleared: the turn is over, the chat is not busy.
  assert _chat_row(cid)["running_status"] is None


def _pending_question_id(chat_id: str):
  db = SessionLocal()
  try:
    return db.query(models.Chat).filter(
      models.Chat.id == chat_id
    ).first().pending_question_id
  finally:
    db.close()


def _open_question_transcript(qid: str):
  return [
    {"role": "user", "content": "help me choose", "ts": 1},
    {"role": "assistant", "ts": 2, "blocks": [
      {"type": "text", "content": "Here are the options."},
      {"type": "question", "question_id": qid,
       "questions": [{"question": "Which one?"}]},
    ]},
  ]


def test_restart_park_restores_open_question_marker_from_transcript():
  """A resumable park re-establishes the open-question marker from the parked
  transcript.

  Regression for the restart-resume-past-an-unanswered-question bug (chat
  0f08c0c3): drain-for-restart calls Finalize (which clears the marker) and
  THEN ParkRun. ParkRun owns the "resumable pause keeps the open question"
  invariant, so it must re-derive the marker even though it enters with the
  marker already None. Without it the resume gate saw None and continued past
  the grayed-out card.
  """
  cid = "park-restore-open-q"
  token = "rt-park-restore-open-q"
  _seed_chat(cid, messages=_open_question_transcript("restart-q"))
  _seed_run(cid, token)
  assert _pending_question_id(cid) is None  # the post-Finalize state

  get_writer().submit(ParkRun(
    chat_id=cid, run_token=token,
    parked_until=datetime(2026, 7, 11, 1, 40),
    park_reason="restart", restart_nonce="nonce-restore-1234",
  )).result(timeout=5)

  assert _run_row(token)["status"] == "parked"
  assert _pending_question_id(cid) == "restart-q"


def test_park_run_leaves_marker_none_when_transcript_has_no_open_question():
  """An ordinary park (tail is normal output) must not invent a marker."""
  cid = "park-no-open-q"
  token = "rt-park-no-open-q"
  _seed_chat(cid, messages=[
    {"role": "user", "content": "do work", "ts": 1},
    {"role": "assistant", "ts": 2,
     "blocks": [{"type": "text", "content": "All done."}]},
  ])
  _seed_run(cid, token)

  get_writer().submit(ParkRun(
    chat_id=cid, run_token=token,
    parked_until=datetime(2026, 7, 11, 1, 40),
    park_reason="restart", restart_nonce="nonce-noq-1234",
  )).result(timeout=5)

  assert _run_row(token)["status"] == "parked"
  assert _pending_question_id(cid) is None


def test_tail_open_question_id_derivation():
  """The shared rule ParkRun and the boot backfill both use."""
  qid = "q-tail"
  assert _tail_open_question_id(_open_question_transcript(qid)) == qid
  # Answered -> not open.
  assert _tail_open_question_id([
    {"role": "assistant", "blocks": [
      {"type": "question", "question_id": qid, "answers": {"Which one?": "A"}}]},
  ]) is None
  # A trailing user message means the assistant is no longer the tail.
  assert _tail_open_question_id(
    _open_question_transcript(qid) + [{"role": "user", "content": "hi"}]
  ) is None
  # Oversized id rejected (the column is VARCHAR(64)).
  assert _tail_open_question_id([
    {"role": "assistant", "blocks": [
      {"type": "question", "question_id": "x" * 65}]},
  ]) is None
  assert _tail_open_question_id([]) is None
  assert _tail_open_question_id(None) is None


def test_restart_park_carries_one_shot_intent_nonce():
  cid = "park-restart-nonce"
  token = "rt-park-restart-nonce"
  _seed_chat(cid)
  _seed_run(cid, token)

  get_writer().submit(ParkRun(
    chat_id=cid,
    run_token=token,
    parked_until=datetime(2026, 7, 11, 1, 40),
    park_reason="restart",
    restart_nonce="nonce-park-1234",
  )).result(timeout=5)

  row = _run_row(token)
  assert row["status"] == "parked"
  assert row["restart_nonce"] == "nonce-park-1234"


def test_restart_park_idempotency_requires_the_same_nonce():
  cid = "park-restart-idempotency"
  token = "rt-park-restart-idempotency"
  _seed_chat(cid)
  _seed_run(
    cid,
    token,
    status="parked",
    parked_until=datetime(2026, 7, 11, 1, 40),
    park_reason="restart",
    restart_nonce="nonce-first-1234",
  )

  same = get_writer().submit(ParkRun(
    chat_id=cid,
    run_token=token,
    parked_until=datetime(2026, 7, 11, 1, 40),
    park_reason="restart",
    restart_nonce="nonce-first-1234",
  )).result(timeout=5)
  different = get_writer().submit(ParkRun(
    chat_id=cid,
    run_token=token,
    parked_until=datetime(2026, 7, 11, 1, 40),
    park_reason="restart",
    restart_nonce="nonce-second-1234",
  )).result(timeout=5)

  assert same is True
  assert different is False
  assert _run_row(token)["restart_nonce"] == "nonce-first-1234"


def test_park_run_missing_exact_row_is_a_noop():
  cid = "park-missing-exact-row"
  _seed_chat(cid)

  parked = get_writer().submit(ParkRun(
    chat_id=cid, run_token="rt-does-not-exist",
    parked_until=datetime(2026, 7, 11, 1, 40), park_reason="restart",
  )).result(timeout=5)

  assert parked is False
  assert _chat_row(cid)["running_status"] is None


def test_park_run_superseded_owner_completes_without_parking():
  """A dying run whose marker a fresh turn took must NOT park (a stale park
  would fire a spurious notify) — its own row closes 'completed' and the
  fresh turn's marker survives, mirroring FinishRun ownership."""
  cid = "park-superseded"
  _seed_chat(cid)
  # A fresh StartTurn claims the marker under rt-new (records ownership).
  get_writer().submit(StartTurn(
    chat_id=cid, run_token="rt-new",
    user_msg={"role": "user", "content": "hi", "ts": 2},
    title_source="hi", default_provider="claude",
  )).result(timeout=5)
  # The dying run's row (created before the fresh claim in real flow).
  _seed_run(cid, "rt-old")

  get_writer().submit(ParkRun(
    chat_id=cid, run_token="rt-old",
    parked_until=datetime(2026, 7, 11, 1, 40), park_reason="rate_limit",
  )).result(timeout=5)

  assert _run_row("rt-old")["status"] == "completed"
  assert _run_row("rt-old")["parked_until"] is None
  assert _run_row("rt-new")["status"] == "running"
  assert _chat_row(cid)["running_status"] == "running"


def test_resolve_park_is_idempotent():
  cid = "park-resolve"
  _seed_chat(cid)
  _seed_run(cid, "rt-resolve", status="parked",
            parked_until=datetime(2026, 7, 10, 1, 0))

  first = get_writer().submit(
    ResolvePark(chat_id=cid, run_token="rt-resolve")
  ).result(timeout=5)
  second = get_writer().submit(
    ResolvePark(chat_id=cid, run_token="rt-resolve")
  ).result(timeout=5)

  assert first is True
  assert second is False
  assert _run_row("rt-resolve")["status"] == "parked_notified"


def test_prepare_auto_resume_is_retryable_and_notification_is_one_shot():
  cid = "park-auto-prepare"
  _seed_chat(cid)
  _seed_run(cid, "rt-auto-prepare", status="parked")

  first = get_writer().submit(PrepareAutoResume(
    chat_id=cid, run_token="rt-auto-prepare",
  )).result(timeout=5)
  second = get_writer().submit(PrepareAutoResume(
    chat_id=cid, run_token="rt-auto-prepare",
  )).result(timeout=5)

  assert first == {"active": True, "notify": True}
  assert second == {"active": True, "notify": False}
  assert _run_row("rt-auto-prepare")["status"] == "resume_pending"


def test_prepare_and_resolve_retire_a_stale_nonlatest_park():
  """A delayed sweep command must never revive or notify an older park."""
  cid = "park-stale-command"
  _seed_chat(cid)
  _seed_run(cid, "rt-old-park", status="parked", started_offset=-30)
  _seed_run(cid, "rt-new-run", status="running", started_offset=30)

  prepared = get_writer().submit(PrepareAutoResume(
    chat_id=cid, run_token="rt-old-park",
  )).result(timeout=5)
  assert prepared == {"active": False, "notify": False}
  assert _run_row("rt-old-park")["status"] == "completed"

  # The same latest-run fence applies to ResolvePark. Re-seed a second stale
  # park so the two commands are independently covered.
  _seed_run(cid, "rt-old-notify", status="parked", started_offset=-20)
  resolved = get_writer().submit(ResolvePark(
    chat_id=cid, run_token="rt-old-notify",
  )).result(timeout=5)
  assert resolved is False
  assert _run_row("rt-old-notify")["status"] == "completed"


def test_parked_probe_latest_run_wins():
  cid = "park-latest"
  _seed_chat(cid)
  until = datetime(2026, 7, 11, 1, 40)
  _seed_run(cid, "rt-latest-old", status="parked", parked_until=until,
            started_offset=-60)

  db = SessionLocal()
  try:
    # Parked row is the latest → the park is honored.
    assert chat_mod._parked_until_for_chat(db, cid) == until
    # A NEWER running row (a fresh turn) hides the stale park immediately.
    _seed_run(cid, "rt-latest-new", status="running", started_offset=60)
    db.expire_all()
    assert chat_mod._parked_until_for_chat(db, cid) is None
  finally:
    db.close()


def test_fresh_start_turn_closes_stale_park():
  """The owner resuming a parked chat themselves (any new send → StartTurn)
  cancels the stale park, so no spurious reset notify fires later."""
  cid = "park-cancel"
  _seed_chat(cid)
  _seed_run(cid, "rt-stale-park", status="parked",
            parked_until=datetime(2026, 7, 11, 1, 40), started_offset=-60)

  get_writer().submit(StartTurn(
    chat_id=cid, run_token="rt-after-park",
    user_msg={"role": "user", "content": "continue", "ts": 2},
    title_source="continue", default_provider="claude",
  )).result(timeout=5)

  assert _run_row("rt-stale-park")["status"] == "interrupted"
  db = SessionLocal()
  try:
    assert chat_mod._parked_until_for_chat(db, cid) is None
  finally:
    db.close()


def test_owner_message_queues_behind_future_limit_park(
  client, auth, db, monkeypatch,
):
  """Normal owner input preserves the parked run; Try now is explicit."""
  cid = "park-owner-queue"
  _seed_chat(cid, auto_resume=True)
  with SessionLocal() as setup_db:
    setup_db.get(models.Chat, cid).agent_settings_json = {
      "model": "claude-opus-4-8",
    }
    setup_db.commit()
  parked_until = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
  _seed_run(
    cid, "rt-park-owner-queue", status="parked",
    parked_until=parked_until, park_reason="usage_limit",
  )
  scheduled = []
  monkeypatch.setattr(
    "app.routes.chats_stream._schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  assert chat_mod.is_chat_running(cid) is False

  response = client.post(
    f"/api/chats/{cid}/messages",
    json={"content": "also check the weekly limit", "cid": "queued-owner"},
    headers=auth,
  )

  assert response.status_code == 202, response.text
  assert response.json()["status"] == "queued"
  assert response.json()["running"] is False, "nothing for the page to stream"
  assert scheduled == []
  assert _run_row("rt-park-owner-queue")["status"] == "parked"
  pending = _chat_row(cid)["pending"]
  accepted_at = pending[0].pop("_owner_input_at")
  assert datetime.fromisoformat(accepted_at).tzinfo == UTC
  from app import owner_typed_messages
  assert owner_typed_messages.stamped_by(cid, pending[0]) is not None  # the owner typed it
  pending[0].pop(owner_typed_messages.STAMP)
  assert pending == [{
    "role": "user",
    "content": "also check the weekly limit",
    "ts": response.json()["ts"],
    "cid": "queued-owner",
  }]


def test_an_empty_send_waits_behind_a_future_limit_park_like_a_message(
  client, auth, db, monkeypatch,
):
  """Send queued messages takes an owner message's admission: the held rows
  rejoin the queue behind the park instead of spending a provider attempt."""
  cid = "park-owner-queue-send"
  _seed_chat(cid, auto_resume=True)
  with SessionLocal() as setup_db:
    chat = setup_db.get(models.Chat, cid)
    chat.agent_settings_json = {"model": "claude-opus-4-8"}
    chat.pending_messages = [{
      "role": "user", "content": "held", "cid": "held-owner", "ts": 1, "held": True,
      "_owner_input_at": "2026-11-06T10:00:00+00:00",
    }]
    setup_db.commit()
  parked_until = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
  _seed_run(
    cid, "rt-park-owner-queue-send", status="parked",
    parked_until=parked_until, park_reason="usage_limit",
  )
  scheduled = []
  monkeypatch.setattr(
    "app.routes.chats_stream._schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )

  response = client.post(
    f"/api/chats/{cid}/messages", json={"content": "", "continuation": "queue"}, headers=auth,
  )

  assert response.status_code == 202, response.text
  assert response.json()["status"] == "queued"
  assert scheduled == []
  assert _run_row("rt-park-owner-queue-send")["status"] == "parked"
  assert [(row["cid"], row.get("held")) for row in _chat_row(cid)["pending"]] == [
    ("held-owner", None),
  ]


def test_an_embedded_owners_empty_send_waits_and_keeps_the_park_resuming(
  db, monkeypatch,
):
  """An embedded chat's principal carries its app's id. Its empty Send only
  releases the owner's own held rows, which carry no app stamp, so it waits
  for the park and the park still resumes by itself afterwards."""
  from app.chat import _future_auto_resuming_limit_park_for_chat
  from app.deps import Principal
  from app.routes import chats_stream
  cid = "park-embedded-owner-empty"
  _seed_chat(cid, auto_resume=True)
  with SessionLocal() as setup_db:
    chat = setup_db.get(models.Chat, cid)
    chat.agent_settings_json = {"model": "claude-opus-4-8"}
    chat.pending_messages = [{
      "role": "user", "content": "held", "cid": "held-owner", "ts": 1, "held": True,
      "_owner_input_at": "2026-11-06T10:00:00+00:00",
    }]
    setup_db.commit()
  _seed_run(
    cid, "rt-park-embedded-empty", status="parked",
    parked_until=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
    park_reason="usage_limit",
  )
  scheduled = []
  monkeypatch.setattr(
    "app.routes.chats_stream._schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  owner = db.query(models.Owner).first()
  embedded = Principal(
    owner=owner, app_id=42, scope="chat_embed", chat_id=cid,
    embed_instance_id="frame", operations=("chat:send",),
  )

  response = asyncio.run(chats_stream._send_queue(cid, db, embedded, False))

  assert response.status_code == 202
  assert scheduled == []
  assert _run_row("rt-park-embedded-empty")["status"] == "parked"
  db.expire_all()
  assert _future_auto_resuming_limit_park_for_chat(db, cid) is not None, (
    "the released rows must not switch off the park's automatic resume"
  )


def test_owner_message_also_waits_behind_a_transient_rate_limit(
  client, auth, db, monkeypatch,
):
  del db
  cid = "park-owner-rate-queue"
  _seed_chat(cid, auto_resume=True)
  with SessionLocal() as setup_db:
    setup_db.get(models.Chat, cid).agent_settings_json = {
      "model": "claude-opus-4-8",
    }
    setup_db.commit()
  _seed_run(
    cid, "rt-park-owner-rate-queue", status="parked",
    parked_until=(
      datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=5)
    ),
    park_reason="rate_limit",
  )
  scheduled = []
  monkeypatch.setattr(
    "app.routes.chats_stream._schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )

  response = client.post(
    f"/api/chats/{cid}/messages",
    json={"content": "keep this with the parked turn", "cid": "rate-owner"},
    headers=auth,
  )

  assert response.status_code == 202, response.text
  assert response.json()["status"] == "queued"
  assert scheduled == []
  assert _run_row("rt-park-owner-rate-queue")["status"] == "parked"


def test_notify_only_park_does_not_capture_an_owner_message(
  client, auth, db, monkeypatch,
):
  del db
  del monkeypatch
  cid = "park-owner-notify-only"
  _seed_chat(cid, auto_resume=False)
  with SessionLocal() as setup_db:
    setup_db.get(models.Chat, cid).agent_settings_json = {
      "model": "claude-opus-4-8",
    }
    setup_db.commit()
  _seed_run(
    cid, "rt-park-owner-notify-only", status="parked",
    parked_until=(
      datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
    ),
    park_reason="usage_limit",
  )
  response = client.post(
    f"/api/chats/{cid}/messages",
    json={"content": "start a new turn now", "cid": "notify-owner"},
    headers=auth,
  )

  assert response.status_code == 202, response.text
  assert response.json()["status"] == "started"
  assert _run_row("rt-park-owner-notify-only")["status"] == "interrupted"
  assert _chat_row(cid)["pending"] == []
  chat_mod.discard_starting(cid)


def test_manual_try_now_preserves_messages_queued_behind_future_limit_park(
  client, auth, monkeypatch,
):
  cid = "park-owner-try-now"
  _seed_chat(cid, auto_resume=True)
  with SessionLocal() as setup_db:
    setup_db.get(models.Chat, cid).agent_settings_json = {
      "model": "claude-opus-4-8",
    }
    setup_db.commit()
  _seed_run(
    cid, "rt-park-owner-try-now", status="parked",
    parked_until=(
      datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
    ),
    park_reason="usage_limit",
  )
  with SessionLocal() as setup_db:
    parked = setup_db.get(models.ChatRun, "rt-park-owner-try-now")
    parked.root_run_id = parked.id
    parked.goal_objective = "Finish the durable Goal"
    parked.goal_id = parked.id
    plan = {
      "tasks": [{"id": "finish", "status": "running"}],
    }
    persist_goal_fixture(setup_db, parked, plan=plan)
    setup_db.commit()
  first = client.post(
    f"/api/chats/{cid}/messages",
    json={"content": "preserve this context", "cid": "queued-context"},
    headers=auth,
  )
  assert first.status_code == 202, first.text
  scheduled = []
  async def capture(messages, **kwargs):
    scheduled.append({"messages": messages, **kwargs})

  monkeypatch.setattr("app.routes.chats_stream.run_chat", capture)
  assert chat_mod.is_chat_running(cid) is False

  response = client.post(
    f"/api/chats/{cid}/messages",
    json={
      "content": "continue", "cid": "manual-early-retry",
      "hidden": True, "continuation": "manual",
    },
    headers=auth,
  )

  assert response.status_code == 202, response.text
  assert response.json()["status"] == "started"
  assert len(scheduled) == 1
  assert scheduled[0]["messages"][-1].content.startswith("Resume the interrupted")
  assert all("preserve this context" not in row.content for row in scheduled[0]["messages"])
  assert all(
    row.get("cid") != "manual-early-retry"
    for row in _chat_row(cid)["messages"]
  )
  assert _run_row(scheduled[0]["run_token"])["continuation"]["reason"] == "manual"
  assert _run_row("rt-park-owner-try-now")["status"] == "interrupted"
  assert [row["cid"] for row in _chat_row(cid)["pending"]] == ["queued-context"]
  with SessionLocal() as db:
    successor = db.query(models.ChatRun).filter(
      models.ChatRun.id == scheduled[0]["run_token"],
    ).one()
    assert successor.root_run_id == "rt-park-owner-try-now"
    assert successor.goal_id == "rt-park-owner-try-now"
    assert successor.goal_objective == "Finish the durable Goal"


@pytest.mark.parametrize(
  ("kind", "result_cid"),
  [
    ("wait_result", "wait-result-manual-product"),
    ("delegation_result", "delegation-result-manual-product"),
  ],
)
def test_manual_resume_defers_product_receipt_until_original_turn_finishes(
  client, auth, monkeypatch, kind, result_cid,
):
  from app.broadcast import remove_broadcast
  from app.continuations import product_result_run_token

  cid = f"park-manual-{kind}"
  _seed_chat(cid, auto_resume=True)
  _seed_run(
    cid,
    f"rt-{kind}-park",
    status="parked",
    parked_until=(
      datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
    ),
    park_reason="usage_limit",
  )
  result = {
    "role": "user",
    "content": f"hidden {kind} receipt",
    "hidden": True,
    "kind": kind,
    "source_work_id": f"source-{kind}",
    "cid": result_cid,
    "ts": 1,
  }
  with SessionLocal() as setup_db:
    if kind == "wait_result":
      # A notice is only a carrier: admission now requires its durable Wait,
      # not merely a correctly shaped message. Keep this result unowned.
      setup_db.add(models.ChatWait(
        id="manual-product", chat_id=cid, created_by_run_id=result["source_work_id"],
        description="Preserved product result", kind="timer", status="met",
        next_check_at=datetime.now(UTC).replace(tzinfo=None),
        deadline_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
      ))
    target = setup_db.get(models.Chat, cid)
    target.agent_settings_json = {"model": "claude-opus-4-8"}
    target.pending_messages = [result]
    setup_db.commit()
  expected_run = product_result_run_token(cid, result)
  claimed_waits = []

  monkeypatch.setattr(
    "app.chat_waits.claim_scheduled_wait_result",
    lambda chat_id, next_user: claimed_waits.append((chat_id, next_user)),
  )

  async def capture(*args, **kwargs):
    pass

  monkeypatch.setattr("app.routes.chats_stream.run_chat", capture)

  response = client.post(
    f"/api/chats/{cid}/messages",
    json={
      "content": "continue",
      "cid": f"manual-{kind}",
      "hidden": True,
      "continuation": "manual",
    },
    headers=auth,
  )

  assert response.status_code == 202, response.text
  assert response.json()["status"] == "started"
  with SessionLocal() as check_db:
    assert check_db.get(models.ChatRun, expected_run) is None
    if kind == "wait_result":
      saved_wait = check_db.get(models.ChatWait, "manual-product")
      assert saved_wait.resume_delivered_at is None and saved_wait.result_disposition is None
  assert claimed_waits == []
  assert _chat_row(cid)["pending"] == [result]

  # The existing ordinary turn-end admission retains the receipt's exact
  # identity; Resume never claims it early.
  promoted = get_writer().submit(PromotePending(
    chat_id=cid, run_token="provisional-next-turn",
  )).result(timeout=5)["promoted"]
  assert promoted["kind"] == kind
  assert promoted["_run_token"] == expected_run
  assert _chat_row(cid)["pending"] == []
  monkeypatch.setattr(chat_mod, "run_chat", capture)

  async def schedule_result():
    assert chat_mod._schedule_continuation(
      chat_id=cid, messages=[], session_id="sess", provider_id="claude",
      next_user=promoted, run_token=expected_run,
    )
    await asyncio.sleep(0)

  asyncio.run(schedule_result())
  assert len(claimed_waits) == 1
  assert claimed_waits[0][0] == cid
  assert claimed_waits[0][1]["kind"] == kind
  assert claimed_waits[0][1]["_run_token"] == expected_run
  chat_mod.discard_starting(cid)
  remove_broadcast(cid)


def test_park_run_strict_tokenless_finishes_all_running_rows():
  cid = "park-tokenless"
  _seed_chat(cid)
  _seed_run(cid, "rt-park-tokenless")

  asyncio.run(chat_mod._park_run_strict(
    cid, "", datetime(2026, 7, 11, 1, 40), "rate_limit",
  ))
  _drain_writer()

  assert _chat_row(cid)["running_status"] is None


# -- (d) the reset sweep -------------------------------------------------------

def _due_park(
  cid: str, token: str, *, pending=None, deleted=False, auto_resume=False,
  auto_restart=True, park_reason=None, messages=None, restart_nonce=None,
  initiated_by_app_id=None,
):
  _seed_chat(
    cid, pending=pending, deleted=deleted, auto_resume=auto_resume,
    auto_restart=auto_restart, messages=messages,
  )
  _seed_run(cid, token, status="parked",
            parked_until=datetime.now(UTC).replace(tzinfo=None)
            - timedelta(minutes=1), park_reason=park_reason,
            restart_nonce=restart_nonce,
            initiated_by_app_id=initiated_by_app_id)


def _delegated_limit_park(
  cid: str,
  token: str,
  *,
  status: str = "resume_pending",
  pending=None,
) -> int:
  """Seed one exact active Delegation-owned provider-limit attempt."""
  _seed_chat(cid, pending=pending, auto_resume=False)
  _seed_run(
    cid,
    token,
    status=status,
    parked_until=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1),
    park_reason="usage_limit",
  )
  with SessionLocal() as db:
    app = models.App(
      slug=f"limit-{cid}", source_dir=f"/tmp/mobius-tests/{cid}",
      name="Subagents", description="", jsx_source="",
    )
    db.add(app)
    db.flush()
    parent_id = f"{cid}-parent"
    db.add(create_chat(
      id=parent_id, title="Parent", messages=[], provider="codex",
    ))
    child = db.get(models.Chat, cid)
    child.created_by_app_id = app.id
    physical = db.get(models.ChatRun, token)
    physical.initiated_by_app_id = app.id
    db.add(models.Delegation(
      id=f"delegation-{cid}", app_id=app.id,
      parent_chat_id=parent_id, parent_root_run_id="parent-root",
      task_key="bounded", child_chat_id=cid, provider="claude",
      model="claude-opus-4-8", effort="low", scope="write", cwd="/data",
      prompt_sha256="digest",
    ))
    db.commit()
    return int(app.id)


def _set_pending_question(cid: str, question_id: str | None) -> None:
  """Set the chat's durable open-question marker (what QuestionCommit does)."""
  db = SessionLocal()
  try:
    chat = db.query(models.Chat).filter(models.Chat.id == cid).first()
    chat.pending_question_id = question_id
    db.commit()
  finally:
    db.close()


def _run_sweep_result():
  db = SessionLocal()
  try:
    return asyncio.run(chat_mod.sweep_reset_parks(db))
  finally:
    db.close()


def _run_sweep():
  return list(_run_sweep_result().resolved)


def _pause_finish_run(monkeypatch):
  """Hold cancellation inside its stop-to-latch window for race tests."""
  entered = asyncio.Event()
  release = asyncio.Event()
  original = chat_mod._finish_run

  async def paused_finish(*args, **kwargs):
    entered.set()
    await release.wait()
    return await original(*args, **kwargs)

  monkeypatch.setattr(chat_mod, "_finish_run", paused_finish)
  return entered, release


def test_sweep_notifies_once_and_resolves(owner_token, monkeypatch):
  del owner_token  # fixture creates the Owner row the notify needs
  calls = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: calls.append(kw) or "notif-id"),
  )
  _due_park("sweep-once", "rt-sweep-once")

  resolved = _run_sweep()

  assert resolved == ["sweep-once"]
  assert len(calls) == 1
  assert "retry" in calls[0]["title"].lower()
  assert "may still be limited" in calls[0]["body"]
  assert "has reset" not in calls[0]["body"]
  assert calls[0]["source_id"] == "sweep-once"
  assert _run_row("rt-sweep-once")["status"] == "parked_notified"

  # A second tick finds nothing parked — the notify is attempted at most once.
  assert _run_sweep() == []
  assert len(calls) == 1


def test_sweep_skips_future_parks(owner_token, monkeypatch):
  del owner_token
  calls = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: calls.append(kw) or "notif-id"),
  )
  _seed_chat("sweep-future")
  _seed_run("sweep-future", "rt-sweep-future", status="parked",
            parked_until=datetime.now(UTC).replace(tzinfo=None)
            + timedelta(hours=1))

  assert _run_sweep() == []
  assert calls == []
  assert _run_row("rt-sweep-future")["status"] == "parked"


def test_sweep_stands_down_while_draining(owner_token, monkeypatch):
  del owner_token
  calls = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: calls.append(kw) or "notif-id"),
  )
  _due_park("sweep-drain", "rt-sweep-drain")

  chat_mod.draining = True
  try:
    assert _run_sweep() == []
  finally:
    chat_mod.draining = False
  assert calls == []
  assert _run_row("rt-sweep-drain")["status"] == "parked"


def test_sweep_resolves_deleted_chat_without_notify(owner_token, monkeypatch):
  del owner_token
  calls = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: calls.append(kw) or "notif-id"),
  )
  _due_park("sweep-deleted", "rt-sweep-deleted", deleted=True)

  resolved = _run_sweep()

  assert resolved == ["sweep-deleted"]
  assert calls == []
  assert _run_row("rt-sweep-deleted")["status"] == "parked_notified"


def test_sweep_processes_a_bounded_batch(owner_token, monkeypatch):
  del owner_token
  monkeypatch.setattr(chat_mod, "CONTINUATION_SWEEP_BATCH_SIZE", 2)
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: "notif-id"),
  )
  for suffix in ("a", "b", "c"):
    _due_park(f"sweep-batch-{suffix}", f"rt-sweep-batch-{suffix}")

  first = _run_sweep()

  assert len(first) == 2
  remaining = {
    token
    for token in ("rt-sweep-batch-a", "rt-sweep-batch-b", "rt-sweep-batch-c")
    if _run_row(token)["status"] == "parked"
  }
  assert len(remaining) == 1
  assert _run_sweep() == [next(iter(remaining)).removeprefix("rt-")]


# -- (e) auto-resume -----------------------------------------------------------

def test_sweep_auto_resume_off_by_default(owner_token, monkeypatch):
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: "notif-id"),
  )
  resumes = []

  async def _fake_resume(chat_id, provider_id, park_token=None):
    del provider_id, park_token
    resumes.append(chat_id)
    return True

  monkeypatch.setattr(chat_mod, "_auto_resume_chat", _fake_resume)
  _due_park("sweep-noauto", "rt-sweep-noauto")

  assert _run_sweep() == ["sweep-noauto"]
  # Notify-only: the setting is off, so nothing is resumed.
  assert resumes == []


def test_sweep_auto_resume_on_starts_one_staggered_continue(
  owner_token, monkeypatch,
):
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: "notif-id"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kw: scheduled.append(kw),
  )
  queued = [{"role": "user", "content": "queued ask", "ts": 5}]
  _due_park(
    "sweep-auto", "rt-sweep-auto", pending=list(queued), auto_resume=True,
  )
  with SessionLocal() as db:
    parked = db.get(models.ChatRun, "rt-sweep-auto")
    db.add(make_goal_run(db,
      id="goal-logical-root", root_run_id="goal-logical-root",
      chat_id="sweep-auto", status="completed", provider="claude",
      started_at=parked.started_at - timedelta(seconds=1),
      goal_id="goal-stable-id", goal_objective="Finish the recovery",
    ))
    parked.root_run_id = "goal-logical-root"
    parked.goal_id = "goal-stable-id"
    parked.goal_objective = "Finish the recovery"
    db.commit()

  try:
    resolved = _run_sweep()

    assert resolved == ["sweep-auto"]
    assert _run_row("rt-sweep-auto")["status"] == "completed"
    assert len(scheduled) == 1
    assert scheduled[0]["chat_id"] == "sweep-auto"
    # Recovery continues A without admitting the later queued ask.
    promoted = scheduled[0]["next_user"]
    assert "queued ask" not in promoted["content"]
    assert promoted["content"].startswith("Resume the interrupted")
    assert promoted["_messages"] == []
    assert promoted["kind"] == "continuation"
    assert promoted["continuation_reason"] == "usage_limit"
    state = _chat_row("sweep-auto")
    assert state["pending"] == queued
    assert state["running_status"] == "running"
    with SessionLocal() as db:
      resumed = db.query(models.ChatRun).filter(
        models.ChatRun.chat_id == "sweep-auto",
        models.ChatRun.status == "running",
      ).one()
      assert resumed.root_run_id == "goal-logical-root"
      assert resumed.goal_id == "goal-stable-id"
      assert resumed.goal_objective == "Finish the recovery"
      assert resumed.continuation_json["reason"] == "usage_limit"
  finally:
    # _schedule_continuation was stubbed, so release the claim it would have
    # handed to the spawned turn.
    chat_mod.discard_starting("sweep-auto")


@pytest.mark.parametrize("app_owned", [True, False])
def test_sweep_auto_resumes_an_active_delegation_under_its_original_identity(
  owner_token, monkeypatch, app_owned,
):
  """Quota suspension must not strand a bounded child behind its parent."""
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: "notif-id"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kw: scheduled.append(kw),
  )
  cid = "sweep-delegation"
  token = "rt-sweep-delegation"
  _due_park(cid, token, auto_resume=False)
  with SessionLocal() as db:
    app = models.App(
      slug="limit-resume-delegation",
      source_dir="/tmp/mobius-tests/limit-resume-delegation",
      name="Subagents", description="", jsx_source="",
    )
    app_id = None
    if app_owned:
      db.add(app)
      db.flush()
      app_id = app.id
    db.add(create_chat(
      id="sweep-delegation-parent", title="Parent", messages=[],
      provider="codex",
    ))
    child = db.get(models.Chat, cid)
    child.created_by_app_id = app_id
    physical = db.get(models.ChatRun, token)
    physical.initiated_by_app_id = app_id
    db.add(models.Delegation(
      id="limit-resume-delegation", app_id=app_id,
      parent_chat_id="sweep-delegation-parent",
      parent_root_run_id="parent-root", task_key="bounded",
      child_chat_id=cid, provider="claude", model="claude-opus-4-8",
      effort="low", scope="write", cwd="/data",
      prompt_sha256="digest",
    ))
    db.commit()

  try:
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    assert scheduled[0]["chat_id"] == cid
    assert _run_row(scheduled[0]["run_token"])["initiated_by_app_id"] == app_id
    assert _run_row(token)["status"] == "completed"
  finally:
    chat_mod.discard_starting(cid)


def test_limit_handoff_hidden_result_preserves_goal_root_and_app(monkeypatch):
  """Recovery keeps its Goal/app identity without delivering a later result."""
  cid = "limit-hidden-result"
  token = f"rt-{cid}"
  goal_id = "goal-hidden-result"
  hidden = {
    "role": "user",
    "content": "The delegated audit found the exact defect.",
    "ts": 5,
    "cid": "delegation-result-hidden",
    "kind": "delegation_result",
    "source_work_id": goal_id,
    "hidden": True,
  }
  app_id = _delegated_limit_park(cid, token, pending=[hidden])
  with SessionLocal() as db:
    root = db.get(models.ChatRun, token)
    root.goal_id = goal_id
    root.goal_objective = "Finish the lifecycle repair"
    persist_goal_fixture(db, root)
    db.commit()
  scheduled = []
  def schedule(**kwargs):
    scheduled.append(kwargs)
    if len(scheduled) == 1:
      chat_mod.discard_starting(cid)
      return False
    return True

  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    schedule,
  )

  try:
    assert not asyncio.run(chat_mod._auto_resume_chat(cid, park_token=token))
    assert asyncio.run(chat_mod._auto_resume_chat(cid, park_token=token))
    assert len(scheduled) == 2
    next_user = scheduled[-1]["next_user"]
    assert next_user["content"].startswith("Resume the interrupted")
    assert next_user["kind"] == "continuation"
    assert _chat_row(cid)["pending"] == [hidden]
    assert next_user["_messages"] == []
    resumed = _run_row(scheduled[-1]["run_token"])
    assert resumed["initiated_by_app_id"] == app_id
    with SessionLocal() as db:
      physical = db.get(models.ChatRun, scheduled[-1]["run_token"])
      assert physical.root_run_id == token
      assert physical.goal_id == goal_id
      assert physical.goal_objective == "Finish the lifecycle repair"
  finally:
    chat_mod.discard_starting(cid)


def test_cancelled_delegation_cannot_mint_a_limit_successor(monkeypatch):
  """Cancellation that wins before the atomic compare-and-swap stays final."""
  from app.delegations import mark_cancelled

  cid = "limit-cancel-before"
  token = f"rt-{cid}"
  _delegated_limit_park(cid, token)
  with SessionLocal() as db:
    row = db.get(models.Delegation, f"delegation-{cid}")
    mark_cancelled(db, row)
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )

  assert asyncio.run(chat_mod._auto_resume_chat(cid, park_token=token)) is False
  assert scheduled == []
  assert _run_row(chat_mod._auto_resume_run_token(token)) is None


def test_cancel_after_atomic_handoff_stops_and_cannot_reattach(monkeypatch):
  """Cancellation after commit retires the successor before any retry."""
  from app.delegations import cancel_delegation_execution

  cid = "limit-cancel-after"
  token = f"rt-{cid}"
  _delegated_limit_park(cid, token)
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )

  assert asyncio.run(chat_mod._auto_resume_chat(cid, park_token=token))
  resume_token = chat_mod._auto_resume_run_token(token)
  assert _run_row(resume_token)["status"] == "running"
  assert asyncio.run(cancel_delegation_execution(f"delegation-{cid}"))
  assert _run_row(resume_token)["status"] == "stopped"
  assert asyncio.run(chat_mod._auto_resume_chat(cid, park_token=token)) is False
  assert len(scheduled) == 1


def test_cancellation_serializes_with_due_auto_resume(monkeypatch):
  """A due retry cannot cross cancellation's stop-to-latch window."""
  from app.delegations import cancel_delegation_execution

  cid = "limit-cancel-resume-race"
  token = f"rt-{cid}"
  delegation_id = f"delegation-{cid}"
  _delegated_limit_park(cid, token)
  entered_finish, release_finish = _pause_finish_run(monkeypatch)

  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs) or True,
  )

  async def scenario():
    cancelling = asyncio.create_task(
      cancel_delegation_execution(delegation_id)
    )
    await entered_finish.wait()
    resuming = asyncio.create_task(
      chat_mod._auto_resume_chat(cid, park_token=token)
    )
    await asyncio.sleep(0)
    assert not resuming.done()
    release_finish.set()
    assert await cancelling is True
    assert await resuming is False

  asyncio.run(scenario())
  assert scheduled == []
  assert _run_row(token)["status"] == "stopped"
  assert _run_row(chat_mod._auto_resume_run_token(token)) is None
  with SessionLocal() as db:
    assert db.get(models.Delegation, delegation_id).cancelled_at is not None


def test_cancellation_serializes_with_committed_successor_reattach(
  monkeypatch,
):
  """An orphan reattach cannot relaunch between stop and cancellation."""
  from app.delegations import cancel_delegation_execution

  cid = "limit-cancel-reattach-race"
  token = f"rt-{cid}"
  delegation_id = f"delegation-{cid}"
  _delegated_limit_park(cid, token)
  scheduled = []

  def first_schedule(**kwargs):
    scheduled.append(kwargs)
    # Match the real scheduler failure path: its transient starting claim is
    # released while the committed successor remains the durable owner.
    chat_mod.discard_starting(cid)
    return False

  monkeypatch.setattr(chat_mod, "_schedule_continuation", first_schedule)
  assert asyncio.run(chat_mod._auto_resume_chat(cid, park_token=token)) is False
  successor = chat_mod._auto_resume_run_token(token)
  assert _run_row(successor)["status"] == "running"

  entered_finish, release_finish = _pause_finish_run(monkeypatch)
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs) or True,
  )

  async def scenario():
    cancelling = asyncio.create_task(
      cancel_delegation_execution(delegation_id)
    )
    await entered_finish.wait()
    reattaching = asyncio.create_task(
      chat_mod._auto_resume_chat(cid, park_token=token)
    )
    await asyncio.sleep(0)
    assert not reattaching.done()
    release_finish.set()
    assert await cancelling is True
    assert await reattaching is False

  asyncio.run(scenario())
  assert len(scheduled) == 1
  assert _run_row(successor)["status"] == "stopped"
  with SessionLocal() as db:
    assert db.get(models.Delegation, delegation_id).cancelled_at is not None


def test_notified_park_cancellation_serializes_with_explicit_retry(
  monkeypatch,
):
  """Try-now cannot revive a notified park while cancellation is latching."""
  from app.delegations import cancel_delegation_execution, retry_limit_park

  cid = "limit-cancel-notified-race"
  token = f"rt-{cid}"
  delegation_id = f"delegation-{cid}"
  _delegated_limit_park(cid, token, status="parked_notified")
  entered_finish, release_finish = _pause_finish_run(monkeypatch)

  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs) or True,
  )

  async def retry():
    with SessionLocal() as db:
      row = db.get(models.Delegation, delegation_id)
      return await retry_limit_park(db, row, run_token=token)

  async def scenario():
    cancelling = asyncio.create_task(
      cancel_delegation_execution(delegation_id)
    )
    await entered_finish.wait()
    retrying = asyncio.create_task(retry())
    await asyncio.sleep(0)
    assert not retrying.done()
    release_finish.set()
    assert await cancelling is True
    assert await retrying is False

  asyncio.run(scenario())
  assert scheduled == []
  assert _run_row(token)["status"] == "stopped"
  assert _run_row(chat_mod._auto_resume_run_token(token)) is None
  with SessionLocal() as db:
    row = db.get(models.Delegation, delegation_id)
    chat = db.get(models.Chat, cid)
    assert row.cancelled_at is not None
    assert chat.auto_resume_on_limit is False
    assert chat.auto_resume_on_restart is False


def test_second_quota_hit_gets_a_new_deterministic_attempt(monkeypatch):
  """A resumed child can park again without attaching to its prior retry."""
  cid = "limit-second-hit"
  first_park = f"rt-{cid}"
  app_id = _delegated_limit_park(cid, first_park)
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )

  try:
    assert asyncio.run(chat_mod._auto_resume_chat(cid, park_token=first_park))
    first_retry = chat_mod._auto_resume_run_token(first_park)
    chat_mod.discard_starting(cid)
    with SessionLocal() as db:
      retried = db.get(models.ChatRun, first_retry)
      retried.status = "resume_pending"
      retried.park_reason = "usage_limit"
      retried.parked_until = (
        datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
      )
      retried.ended_at = datetime.now(UTC).replace(tzinfo=None)
      db.commit()

    assert asyncio.run(chat_mod._auto_resume_chat(cid, park_token=first_retry))
    second_retry = chat_mod._auto_resume_run_token(first_retry)
    assert second_retry != first_retry
    assert scheduled[-1]["run_token"] == second_retry
    assert _run_row(second_retry)["initiated_by_app_id"] == app_id
    assert _run_row(first_retry)["status"] == "completed"
  finally:
    chat_mod.discard_starting(cid)


def test_limit_auto_resumes_are_staggered_not_blocked_by_live_work(
  owner_token, monkeypatch,
):
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: "notif-id"),
  )
  clock = [100.0]
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: clock[0])
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  first, second = "stagger-a", "stagger-b"
  _due_park(first, f"rt-{first}", auto_resume=True)
  _due_park(second, f"rt-{second}", auto_resume=True)
  unrelated = _Handle(f"unrelated-live-{uuid.uuid4()}")
  registry.register(unrelated)

  try:
    assert len(_run_sweep()) == 1
    assert len(scheduled) == 1
    first_started = scheduled[0]["chat_id"]
    assert first_started in {first, second}

    # A repeated event-driven sweep inside the stagger does not launch the
    # rest of the due batch, even though its durable row stays retryable.
    assert _run_sweep() == []
    assert len(scheduled) == 1

    # Once the short stagger elapses, the next chat starts even while both the
    # unrelated turn and the first continuation are still live.
    clock[0] += chat_mod.LIMIT_AUTO_RESUME_STAGGER_SECS
    assert len(_run_sweep()) == 1
    assert {item["chat_id"] for item in scheduled} == {first, second}
  finally:
    registry.unregister(unrelated.chat_id, unrelated.kind)
    chat_mod.discard_starting(first)
    chat_mod.discard_starting(second)


# -- early retry once the provider reports room ---------------------------------

def _stale_reset_park(
  cid: str, token: str, *, auto_resume=True, parked_for=timedelta(hours=1),
  status="parked",
):
  """A usage-limit park whose reported reset is still days away."""
  _seed_chat(cid, auto_resume=auto_resume)
  now = datetime.now(UTC).replace(tzinfo=None)
  _seed_run(
    cid, token, status=status, park_reason="usage_limit",
    parked_until=now + timedelta(days=5),
  )
  with SessionLocal() as db:
    db.get(models.ChatRun, token).ended_at = now - parked_for
    db.commit()


def _usage_reading(*used_percents, state="ready", stale=False, **extra):
  return {
    "state": state,
    "stale": stale,
    "windows": [
      {"id": f"window-{index}", "used_percent": used}
      for index, used in enumerate(used_percents)
    ],
    **extra,
  }


def _fake_usage(monkeypatch, reading):
  reads = []

  async def read(provider_id, data_dir, **kwargs):
    del data_dir, kwargs
    reads.append(provider_id)
    return reading

  monkeypatch.setattr("app.provider_usage.read_provider_usage", read)
  return reads


def _record_continuations(monkeypatch):
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: "notif-id"),
  )
  return scheduled


def test_opted_in_limit_park_continues_before_a_stale_reset_once_the_provider_reports_room(
  owner_token, monkeypatch,
):
  del owner_token
  scheduled = _record_continuations(monkeypatch)
  reads = _fake_usage(monkeypatch, _usage_reading(6, 14))
  cid = "early-ready"
  _stale_reset_park(cid, f"rt-{cid}")

  try:
    assert _run_sweep() == [cid]
    assert reads == ["claude"]
    assert [item["chat_id"] for item in scheduled] == [cid]
    assert _run_row(f"rt-{cid}")["status"] == "completed"
  finally:
    chat_mod.discard_starting(cid)


@pytest.mark.parametrize("reading", [
  _usage_reading(100, 14),
  _usage_reading(6, 14, stale=True),
  _usage_reading(state="unavailable"),
  _usage_reading(state="unavailable", refused=True),
  _usage_reading(state="disconnected"),
], ids=["window-full", "stale", "unavailable", "refused", "disconnected"])
def test_limit_park_keeps_its_check_time_without_fresh_evidence_of_room(
  owner_token, monkeypatch, reading,
):
  del owner_token
  scheduled = _record_continuations(monkeypatch)
  _fake_usage(monkeypatch, reading)
  cid = "early-no-evidence"
  _stale_reset_park(cid, f"rt-{cid}")

  assert _run_sweep() == []
  assert scheduled == []
  assert _run_row(f"rt-{cid}")["status"] == "parked"


def test_ready_reading_never_resolves_or_notifies_a_park_it_would_not_resume(
  owner_token, monkeypatch,
):
  del owner_token
  scheduled = _record_continuations(monkeypatch)
  notices = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: notices.append(kw) or "notif-id"),
  )
  reads = _fake_usage(monkeypatch, _usage_reading(6, 14))
  _stale_reset_park("early-notify-only", "rt-early-notify-only", auto_resume=False)
  _stale_reset_park("early-question", "rt-early-question")
  _set_pending_question("early-question", "q-open")

  assert _run_sweep() == []
  assert scheduled == []
  assert notices == []
  assert _run_row("rt-early-notify-only")["status"] == "parked"
  assert _run_row("rt-early-question")["status"] == "parked"
  # A chat that did not opt in to automatic retries never triggers a probe.
  _set_pending_question("early-question", None)
  with SessionLocal() as db:
    db.get(models.Chat, "early-question").auto_resume_on_limit = False
    db.commit()
  chat_mod._next_limit_ready_probe_at = 0.0
  reads.clear()
  assert _run_sweep() == []
  assert reads == []


def test_early_retries_are_considered_at_most_once_per_interval(
  owner_token, monkeypatch,
):
  del owner_token
  _record_continuations(monkeypatch)
  clock = [100.0]
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: clock[0])
  reads = _fake_usage(monkeypatch, _usage_reading(100, 14))
  _stale_reset_park("probe-a", "rt-probe-a")
  _stale_reset_park("probe-b", "rt-probe-b")

  assert _run_sweep() == []
  assert _run_sweep() == []
  assert reads == ["claude"]

  clock[0] += chat_mod.LIMIT_READY_PROBE_INTERVAL_SECS
  assert _run_sweep() == []
  assert reads == ["claude", "claude"]


def test_early_retry_waits_longer_after_each_limit_park_in_the_same_lineage(
  owner_token, monkeypatch,
):
  del owner_token
  scheduled = _record_continuations(monkeypatch)
  reads = _fake_usage(monkeypatch, _usage_reading(6, 14))
  base = chat_mod.LIMIT_READY_RETRY_BASE_DELAY
  monkeypatch.setattr(chat_mod, "LIMIT_READY_PROBE_INTERVAL_SECS", 0.0)

  _stale_reset_park("early-fresh", "rt-early-fresh", parked_for=base / 2)
  assert _run_sweep() == []
  assert reads == []

  cid = "early-lineage"
  _stale_reset_park(cid, f"rt-{cid}", parked_for=base * 1.5)
  _seed_run(
    cid, f"rt-{cid}-first", status="completed", park_reason="usage_limit",
    started_offset=-7200,
  )
  with SessionLocal() as db:
    db.get(models.ChatRun, f"rt-{cid}").root_run_id = f"rt-{cid}-first"
    db.commit()
  # One earlier limit park in this lineage doubles the wait to 2x the base.
  assert _run_sweep() == []
  assert scheduled == []

  with SessionLocal() as db:
    db.get(models.ChatRun, f"rt-{cid}").ended_at = (
      datetime.now(UTC).replace(tzinfo=None) - base * 2.5
    )
    db.commit()
  try:
    assert _run_sweep() == [cid]
    assert [item["chat_id"] for item in scheduled] == [cid]
    assert _run_row("rt-early-fresh")["status"] == "parked"
  finally:
    chat_mod.discard_starting(cid)


def test_due_parks_are_settled_without_waiting_on_a_usage_read(
  owner_token, monkeypatch,
):
  del owner_token
  scheduled = _record_continuations(monkeypatch)
  reads = _fake_usage(monkeypatch, _usage_reading(6, 14))
  _due_park("due-first", "rt-due-first")
  _stale_reset_park("early-later", "rt-early-later")

  assert _run_sweep() == ["due-first"]
  assert reads == []
  assert _run_row("rt-early-later")["status"] == "parked"

  try:
    assert _run_sweep() == ["early-later"]
    assert reads == ["claude"]
    assert [item["chat_id"] for item in scheduled] == ["early-later"]
  finally:
    chat_mod.discard_starting("early-later")


def test_an_early_retry_held_by_the_stagger_starts_on_a_later_sweep(
  owner_token, monkeypatch,
):
  del owner_token
  scheduled = _record_continuations(monkeypatch)
  cid = "early-pending"
  _stale_reset_park(cid, f"rt-{cid}", status="resume_pending")

  try:
    assert _run_sweep() == [cid]
    assert [item["chat_id"] for item in scheduled] == [cid]
  finally:
    chat_mod.discard_starting(cid)


def test_a_cancelled_early_retry_does_not_hold_back_other_chats(
  owner_token, monkeypatch,
):
  del owner_token
  scheduled = _record_continuations(monkeypatch)
  _fake_usage(monkeypatch, _usage_reading(6, 14))
  # Chosen to continue early, then the owner turned automatic retries off.
  _stale_reset_park(
    "early-cancelled", "rt-early-cancelled", auto_resume=False,
    status="resume_pending",
  )
  _stale_reset_park("early-next", "rt-early-next")

  try:
    assert _run_sweep() == ["early-cancelled"]
    assert _run_sweep() == ["early-next"]
    assert [item["chat_id"] for item in scheduled] == ["early-next"]
  finally:
    chat_mod.discard_starting("early-next")


def test_waiting_chats_never_hide_one_that_can_resume_early(
  owner_token, monkeypatch,
):
  del owner_token
  scheduled = _record_continuations(monkeypatch)
  _fake_usage(monkeypatch, _usage_reading(6, 14))
  monkeypatch.setattr(chat_mod, "CONTINUATION_SWEEP_BATCH_SIZE", 2)
  for index in range(3):
    cid = f"early-a-waiting-{index}"
    _stale_reset_park(cid, f"rt-{cid}")
    _set_pending_question(cid, f"q-{index}")
  _stale_reset_park("early-z", "rt-early-z")

  try:
    assert _run_sweep() == ["early-z"]
    assert [item["chat_id"] for item in scheduled] == ["early-z"]
  finally:
    chat_mod.discard_starting("early-z")


def test_early_retry_judges_room_for_the_chats_own_model(
  owner_token, monkeypatch,
):
  del owner_token
  scheduled = _record_continuations(monkeypatch)
  reading = _usage_reading(6)
  reading["windows"].append({"id": "seven_day_opus", "used_percent": 100})
  _fake_usage(monkeypatch, reading)
  for cid, model in (("early-opus", "claude-opus-5-5"), ("early-sonnet", "claude-sonnet-5")):
    _stale_reset_park(cid, f"rt-{cid}")
    with SessionLocal() as db:
      db.get(models.Chat, cid).agent_settings_json = {"model": model}
      db.commit()

  try:
    assert _run_sweep() == ["early-sonnet"]
    assert _run_row("rt-early-opus")["status"] == "parked"
    assert [item["chat_id"] for item in scheduled] == ["early-sonnet"]
  finally:
    chat_mod.discard_starting("early-sonnet")


def test_early_retry_judges_the_model_chosen_when_the_provider_answers(
  owner_token, monkeypatch,
):
  del owner_token
  scheduled = _record_continuations(monkeypatch)
  cid = "early-switched"
  _stale_reset_park(cid, f"rt-{cid}")

  def choose(model):
    with SessionLocal() as db:
      db.get(models.Chat, cid).agent_settings_json = {"model": model}
      db.commit()

  choose("claude-sonnet-5")
  reading = _usage_reading(6)
  reading["windows"].append({"id": "seven_day_opus", "used_percent": 100})

  async def switch_during_the_read(provider_id, data_dir):
    del provider_id, data_dir
    choose("claude-opus-5-5")
    return reading

  monkeypatch.setattr(
    "app.provider_usage.read_provider_usage", switch_during_the_read,
  )
  assert _run_sweep() == []
  assert scheduled == []
  assert _run_row(f"rt-{cid}")["status"] == "parked"


def test_restart_park_auto_continues_with_product_marker(
  owner_token, monkeypatch,
):
  del owner_token
  notifications = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda *args, **kwargs: notifications.append(kwargs) or "notif-id"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  cid = "restart-auto"
  token = f"rt-{cid}"
  nonce = "restart-nonce-auto"
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce",
    lambda: nonce,
  )
  _due_park(
    cid, token, auto_restart=True,
    park_reason="restart", restart_nonce=nonce,
  )

  try:
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    marker = scheduled[0]["next_user"]
    assert marker["kind"] == "continuation"
    assert marker["continuation_reason"] == "restart"
    assert marker["_messages"] == []
    state = _chat_row(cid)
    assert state["pending"] == []
    assert all(
      row.get("cid") != f"restart-resume-{token}"
      for row in state["messages"]
    )
    assert _run_row(scheduled[0]["run_token"])["continuation"]["reason"] == "restart"
    assert _run_row(token)["status"] == "completed"
    assert notifications[0]["title"] == "Möbius restarted"
    assert "limit" not in notifications[0]["body"].lower()
  finally:
    chat_mod.discard_starting(cid)


def test_restart_parks_resume_while_late_platform_edits_are_pending(
  owner_token, monkeypatch,
):
  # Update merge-back does not bypass the restart nonce, but does not hold it.
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "notif-id"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  cid = "restart-held-for-late-edits"
  token = f"rt-{cid}"
  nonce = "restart-nonce-held"
  monkeypatch.setattr("app.restart_ledger.authorized_restart_nonce", lambda: nonce)
  _due_park(cid, token, auto_restart=True, park_reason="restart", restart_nonce=nonce)
  monkeypatch.setattr("app.platform_update.late_edits_pending", lambda: True)

  try:
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
  finally:
    chat_mod.discard_starting(cid)


@pytest.mark.parametrize("park_status", ["parked", "resume_pending"])
def test_second_planned_restart_carries_acknowledged_park_without_live_runner(
  owner_token, monkeypatch, park_status,
):
  del owner_token
  cid, token = "restart-chain", "rt-restart-chain"
  _due_park(cid, token, park_reason="restart", restart_nonce="boot-one")
  with SessionLocal() as db:
    db.get(models.ChatRun, token).status = park_status
    db.commit()
  monkeypatch.setattr("app.restart_ledger.authorized_restart_nonce", lambda: "boot-one")
  accepted = asyncio.run(chat_mod.prepare_restart_intents("boot-two"))
  assert accepted == [{"chat_id": cid, "run_token": token}]
  assert _run_row(token)["restart_nonce"] == "boot-two"
  assert _run_row(token)["status"] == park_status
  assert asyncio.run(chat_mod.prepare_restart_intents("boot-two")) == accepted


@pytest.mark.parametrize("case", [
  "missing_ack", "wrong_nonce", "missing_nonce", "limit", "deleted", "superseded", "terminal",
])
def test_second_restart_never_adopts_unauthorized_or_superseded_park(case):
  cid, token = "carry-reject", "rt-carry-reject"
  old_nonce = None if case == "missing_nonce" else "wrong" if case == "wrong_nonce" else "boot-one"
  _due_park(cid, token, park_reason="usage_limit" if case == "limit" else "restart",
            restart_nonce=old_nonce, deleted=case == "deleted")
  if case == "superseded":
    _seed_run(cid, "fresh-carry-run", status="completed", started_offset=1)
  if case == "terminal":
    with SessionLocal() as db:
      db.get(models.ChatRun, token).status = "interrupted"
      db.commit()
  before = _run_row(token)
  accepted = get_writer().submit(PrepareRestartIntents(
    restart_nonce="boot-two", previous_restart_nonce="" if case == "missing_ack" else "boot-one",
  )).result(timeout=5)
  assert accepted == []
  assert _run_row(token) == before


def test_restart_preserves_a_hidden_owner_group_without_queueing_continue(
  owner_token, monkeypatch,
):
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "notif-id"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  cid = "restart-hidden-owner-group"
  token = f"rt-{cid}"
  nonce = "restart-nonce-hidden-owner-group"
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce", lambda: nonce,
  )
  _due_park(
    cid,
    token,
    auto_restart=True,
    park_reason="restart",
    restart_nonce=nonce,
    pending=[{
      "role": "user",
      "content": "hidden recovery payload",
      "ts": 3,
      "cid": "hidden-recovery",
      "hidden": True,
    }],
  )

  try:
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    assert scheduled[0]["next_user"]["content"].startswith("Resume the interrupted")
    state = _chat_row(cid)
    assert [row["cid"] for row in state["pending"]] == ["hidden-recovery"]
    assert all(
      row.get("cid") != f"restart-resume-{token}"
      for row in state["messages"]
    )
  finally:
    chat_mod.discard_starting(cid)


def test_app_initiated_restart_preserves_attribution_and_continues(
  owner_token, monkeypatch,
):
  """The restart policy applies to app chats without losing ownership."""
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "notif-id"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  cid = "restart-app-attributed"
  token = f"rt-{cid}"
  nonce = "restart-nonce-app-attributed"
  app_id = 42
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce", lambda: nonce,
  )
  _due_park(
    cid,
    token,
    auto_restart=True,
    park_reason="restart",
    restart_nonce=nonce,
    initiated_by_app_id=app_id,
  )

  try:
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    resumed_run = _run_row(scheduled[0]["run_token"])
    assert resumed_run["initiated_by_app_id"] == app_id
    assert scheduled[0]["next_user"]["_messages"] == []
    assert resumed_run["continuation"]["reason"] == "restart"
  finally:
    chat_mod.discard_starting(cid)


def test_restart_does_not_absorb_newly_queued_app_work(
  owner_token, monkeypatch,
):
  """A restart restores its exact run, not later unattended app messages."""
  del owner_token
  notifications = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda *args, **kwargs: notifications.append(kwargs) or "notif-id"),
  )
  resumes = []

  async def _fake_resume(*args, **kwargs):
    resumes.append((args, kwargs))
    return True

  monkeypatch.setattr(chat_mod, "_auto_resume_chat", _fake_resume)
  cid = "restart-app-work-queued"
  token = f"rt-{cid}"
  nonce = "restart-nonce-app-work-queued"
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce", lambda: nonce,
  )
  _due_park(
    cid,
    token,
    auto_restart=True,
    park_reason="restart",
    restart_nonce=nonce,
    pending=[{
      "role": "user",
      "content": "new app work",
      "ts": 3,
      "_initiated_by_app_id": 42,
    }],
  )

  assert _run_sweep() == [cid]
  assert resumes == []
  assert _run_row(token)["status"] == "interrupted"
  assert notifications[0]["title"] == "Möbius restarted"


def test_owner_message_queued_after_app_restart_does_not_take_over_recovery(
  owner_token, monkeypatch,
):
  """A resumes with its original app authority; queued owner B stays separate."""
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "notif-id"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  cid = "restart-app-owner-takeover"
  token = f"rt-{cid}"
  nonce = "restart-nonce-app-owner-takeover"
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce", lambda: nonce,
  )
  _due_park(
    cid,
    token,
    auto_restart=True,
    park_reason="restart",
    restart_nonce=nonce,
    initiated_by_app_id=42,
    pending=[{
      "role": "user",
      "content": "owner follow-up",
      "ts": 3,
    }],
  )

  try:
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    resumed_run = _run_row(scheduled[0]["run_token"])
    assert resumed_run["initiated_by_app_id"] == 42
    assert scheduled[0]["next_user"]["content"].startswith("Resume the interrupted")
    assert _chat_row(cid)["pending"][0]["content"] == "owner follow-up"
  finally:
    chat_mod.discard_starting(cid)


def test_startup_sweep_uses_one_captured_restart_authorization(
  owner_token, monkeypatch,
):
  """The pre-yield pass must not depend on a second ledger read."""
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "notif-id"),
  )
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce",
    lambda: (_ for _ in ()).throw(AssertionError("unexpected reread")),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  cid = "restart-captured-authorization"
  token = f"rt-{cid}"
  nonce = "restart-nonce-captured"
  _due_park(
    cid, token, auto_restart=True,
    park_reason="restart", restart_nonce=nonce,
  )

  db = SessionLocal()
  try:
    result = asyncio.run(chat_mod.sweep_reset_parks(
      db, restart_authorization=nonce,
    ))
  finally:
    db.close()

  try:
    assert list(result.resolved) == [cid]
    assert len(scheduled) == 1
  finally:
    chat_mod.discard_starting(cid)


def test_restart_park_waiting_on_question_stays_manual(
  owner_token, monkeypatch,
):
  del owner_token
  notifications = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda *args, **kwargs: notifications.append(kwargs) or "notif-id"),
  )
  resumes = []

  async def _fake_resume(*args, **kwargs):
    resumes.append((args, kwargs))
    return True

  monkeypatch.setattr(chat_mod, "_auto_resume_chat", _fake_resume)
  cid = "restart-question"
  token = f"rt-{cid}"
  nonce = "restart-nonce-question"
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce",
    lambda: nonce,
  )
  _due_park(
    cid,
    token,
    auto_restart=True,
    park_reason="restart",
    restart_nonce=nonce,
    messages=[
      {"role": "user", "content": "help me choose", "ts": 1},
      {
        "role": "assistant",
        "ts": 2,
        "blocks": [
          {
            "type": "error",
            "message": chat_mod.PAUSED_FOR_RESTART_MESSAGE,
            "pause": {"kind": "restart"},
          },
          {
            "type": "question",
            "question_id": "restart-q",
            "questions": [{"question": "Which one?"}],
          },
        ],
      },
    ],
  )
  # A parked turn waiting on a question carries the durable open-question marker
  # (QuestionCommit set it; ParkRun kept it across the restart). That marker is
  # what keeps auto-resume manual — the answer is the continuation.
  _set_pending_question(cid, "restart-q")

  assert _run_sweep() == [cid]
  assert resumes == []
  assert _run_row(f"rt-{cid}")["status"] == "interrupted"
  assert notifications[0]["title"] == "Möbius restarted"


def test_restart_park_policy_off_resolves_to_manual_interruption(
  owner_token, monkeypatch,
):
  del owner_token
  notifications = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda *args, **kwargs: notifications.append(kwargs) or "notif-id"),
  )
  cid = "restart-policy-off"
  token = f"rt-{cid}"
  nonce = "restart-nonce-policy"
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce",
    lambda: nonce,
  )
  # Usage-limit continuation is deliberately on. The independent restart
  # policy remains off, proving the causes do not share consent.
  _due_park(
    cid, token, auto_resume=True, auto_restart=False,
    park_reason="restart", restart_nonce=nonce,
  )

  assert _run_sweep() == [cid]
  assert _run_row(f"rt-{cid}")["status"] == "interrupted"
  assert notifications[0]["title"] == "Möbius restarted"
  assert "limit" not in notifications[0]["body"].lower()


def test_restart_park_without_current_boot_ack_stays_manual(
  owner_token, monkeypatch,
):
  """OOM after DB park but before supervisor acceptance cannot auto-replay."""
  del owner_token
  notifications = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda *args, **kwargs: notifications.append(kwargs) or "notif-id"),
  )
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce", lambda: None,
  )
  cid = "restart-no-ack"
  token = f"rt-{cid}"
  _due_park(
    cid, token, auto_restart=True, park_reason="restart",
    restart_nonce="unaccepted-nonce-1234",
    messages=[
      {"role": "user", "content": "do work", "ts": 1},
      {"role": "assistant", "ts": 2, "content": "", "blocks": [{
        "type": "error", "message": chat_mod.PAUSED_FOR_RESTART_MESSAGE,
        "resumable": True, "pause": {"kind": "restart"},
      }]},
    ],
  )

  assert _run_sweep() == [cid]
  assert _run_row(token)["status"] == "interrupted"
  assert _run_row(token)["restart_nonce"] is None
  assert notifications[0]["title"] == "Möbius restarted"
  # The drained card no longer promises the continuation that fell back.
  pause = _chat_row(cid)["messages"][-1]["blocks"][-1]["pause"]
  assert pause == {"kind": "restart", "manual": True}


def test_restart_park_with_no_nonce_never_matches_missing_ack(
  owner_token, monkeypatch,
):
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "notif-id"),
  )
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce", lambda: None,
  )
  cid = "restart-no-nonce"
  token = f"rt-{cid}"
  _due_park(
    cid, token, auto_restart=True, park_reason="restart",
    restart_nonce=None,
  )

  assert _run_sweep() == [cid]
  assert _run_row(token)["status"] == "interrupted"


def test_restart_park_rejects_ack_for_the_wrong_nonce(
  owner_token, monkeypatch,
):
  del owner_token
  cid = "restart-wrong-ack"
  token = f"rt-{cid}"
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "notif-id"),
  )
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce",
    lambda: "different-nonce-1234",
  )
  _due_park(
    cid,
    token,
    auto_restart=True,
    park_reason="restart",
    restart_nonce="db-nonce-12345678",
  )

  assert _run_sweep() == [cid]
  assert _run_row(token)["status"] == "interrupted"
  assert _run_row(token)["restart_nonce"] is None


def test_restart_spawn_failure_reattaches_deterministic_successor(
  owner_token, monkeypatch,
):
  del owner_token
  cid = "restart-spawn-failure"
  token = f"rt-{cid}"
  nonce = "restart-nonce-spawn"
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "notif-id"),
  )
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce",
    lambda: nonce,
  )
  _due_park(
    cid, token, auto_restart=True, park_reason="restart",
    restart_nonce=nonce,
  )
  original_create_broadcast = chat_mod.create_broadcast

  def _spawn_fails(chat_id):
    del chat_id
    raise RuntimeError("spawn failed")

  monkeypatch.setattr(chat_mod, "create_broadcast", _spawn_fails)
  try:
    assert _run_sweep() == []
  finally:
    monkeypatch.setattr(
      chat_mod, "create_broadcast", original_create_broadcast,
    )

  row = _run_row(token)
  assert row["status"] == "completed"
  assert row["restart_nonce"] is None
  resume_token = chat_mod._auto_resume_run_token(token)
  assert _run_row(resume_token)["status"] == "running"
  state = _chat_row(cid)
  assert state["running_status"] == "running"
  assert state["pending"] == []
  assert all(
    row.get("cid") != f"restart-resume-{token}"
    for row in state["messages"]
  )
  assert _run_row(resume_token)["continuation"]["reason"] == "restart"

  # Both the runtime wedge sweep and cold-start reconciliation preserve the
  # exact no-output successor. The consumed one-shot nonce is not needed to
  # trust a writer-committed continuation with a validated causal envelope.
  with SessionLocal() as db:
    predecessor = db.get(models.ChatRun, token)
    persisted = db.get(models.ChatRun, resume_token)
    predecessor.started_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(
      minutes=11,
    )
    persisted.started_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(
      minutes=10,
    )
    db.commit()
  with SessionLocal() as db:
    assert asyncio.run(chat_mod.sweep_wedged_runs(db)) == []
  assert _run_row(resume_token)["status"] == "running"
  with SessionLocal() as db:
    assert chat_mod.safe_auto_resume_startup_orphan(
      db, db.get(models.Chat, cid), db.get(models.ChatRun, resume_token),
    )
    recovered = chat_mod.reconcile_startup_chats(db)
  assert cid not in recovered.manual
  assert _run_row(resume_token)["status"] == "running"

  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  try:
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    assert scheduled[0]["run_token"] == resume_token
    assert scheduled[0]["next_user"]["cid"] == f"restart-resume-{token}"
  finally:
    chat_mod.discard_starting(cid)
  assert _chat_row(cid)["pending"] == []


@pytest.mark.parametrize("park_reason", ["restart", "usage_limit", "storage", "memory"])
@pytest.mark.parametrize("admitted", [True, None])
@pytest.mark.parametrize("new_restart_authorized", [False, True])
def test_no_output_successor_requires_non_admission_or_exact_new_restart(
  owner_token, monkeypatch, park_reason, admitted, new_restart_authorized,
):
  """No transcript output cannot renew a consumed restart or retry authority."""
  del owner_token
  cid, park_token = "admitted-successor", "rt-admitted-source"
  nonce = "original-restart-nonce"
  monkeypatch.setattr("app.restart_ledger.authorized_restart_nonce", lambda: nonce)
  monkeypatch.setattr("app.push.notify_owner_async", _async_notify(lambda **kwargs: "notice"))
  _due_park(cid, park_token, auto_resume=True, park_reason=park_reason,
            restart_nonce=nonce if park_reason == "restart" else None)
  # Simulate task creation failing after the continuation's writer commit.
  monkeypatch.setattr(chat_mod, "_schedule_continuation", lambda **kwargs: False)
  assert _run_sweep() == []
  chat_mod.discard_starting(cid)
  successor = chat_mod._auto_resume_run_token(park_token)
  fresh_nonce = "newly-approved-restart-nonce"
  with SessionLocal() as db:
    run = db.get(models.ChatRun, successor)
    assert run.provider_execution_admitted is False
    run.provider_execution_admitted = admitted
    run.goal_objective = "Finish the same Goal"
    run.goal_id = "original-goal"
    persist_goal_fixture(db, run)
    if new_restart_authorized:
      run.restart_nonce = fresh_nonce
    db.commit()
    assert not chat_mod.safe_auto_resume_startup_orphan(db, db.get(models.Chat, cid), run)

  scheduled = []
  monkeypatch.setattr(chat_mod, "_schedule_continuation", lambda **kwargs: scheduled.append(kwargs))
  assert _run_sweep() == []
  assert scheduled == []
  with SessionLocal() as db:
    result = chat_mod.reconcile_startup_chats(
      db, restart_authorization=fresh_nonce if new_restart_authorized else nonce,
    )
  if not new_restart_authorized:
    assert result.manual == [cid]
    assert _run_row(successor)["status"] == "interrupted"
    assert _run_sweep() == []
    assert scheduled == []
    return

  assert result.manual == []
  assert result.restart_parks == [cid]
  assert _run_row(successor)["status"] == "parked"
  monkeypatch.setattr("app.restart_ledger.authorized_restart_nonce", lambda: fresh_nonce)
  try:
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    next_token = chat_mod._auto_resume_run_token(successor)
    assert scheduled[0]["run_token"] == next_token
    with SessionLocal() as db:
      next_run = db.get(models.ChatRun, next_token)
      assert next_run.provider_execution_admitted is False
      assert next_run.goal_id == "original-goal"
      assert next_run.goal_objective == "Finish the same Goal"
    assert _run_row(successor)["restart_nonce"] is None
  finally:
    chat_mod.discard_starting(cid)


def test_unacknowledged_restart_pending_cannot_bypass_via_idle_sweep(
  monkeypatch,
):
  cid = "restart-idle-bypass"
  token = f"rt-{cid}"
  _seed_chat(
    cid,
    pending=[{
      "role": "user",
      "content": "continue",
      "ts": 1,
      "cid": f"restart-resume-{token}",
      "kind": "auto_continuation",
      "continuation_reason": "restart",
    }],
  )
  _seed_run(
    cid, token, status="interrupted", park_reason="restart",
    restart_nonce=None,
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )

  db = SessionLocal()
  try:
    assert asyncio.run(chat_mod.sweep_idle_pending_chats(db)) == []
  finally:
    db.close()
  assert scheduled == []
  assert _chat_row(cid)["pending"]


def test_owner_send_releases_restart_manual_hold():
  """Manual recovery remains available after automatic replay fails closed."""
  cid = "restart-manual-owner-send"
  token = f"rt-{cid}"
  _seed_chat(cid)
  _seed_run(
    cid, token, status="interrupted", park_reason="restart",
    restart_nonce=None, started_offset=-60,
  )

  db = SessionLocal()
  try:
    assert chat_mod._restart_manual_hold_for_chat(db, cid) is True
  finally:
    db.close()

  get_writer().submit(StartTurn(
    chat_id=cid,
    run_token=f"{token}-manual",
    user_msg={
      "role": "user",
      "content": "continue",
      "ts": 2,
      "cid": f"manual-resume-{token}",
    },
    title_source="continue",
    default_provider="claude",
  )).result(timeout=5)

  db = SessionLocal()
  try:
    assert chat_mod._restart_manual_hold_for_chat(db, cid) is False
  finally:
    db.close()
  assert _run_row(f"{token}-manual")["status"] == "running"


def test_owner_send_drains_preserved_queue_and_releases_restart_hold():
  """The real stale-pending owner-send path is not blocked by the hold."""
  cid = "restart-manual-pending-send"
  token = f"rt-{cid}"
  _seed_chat(
    cid,
    pending=[{
      "role": "user",
      "content": "continue",
      "ts": 1,
      "cid": f"restart-resume-{token}",
      "kind": "auto_continuation",
      "continuation_reason": "restart",
    }],
  )
  _seed_run(
    cid, token, status="interrupted", park_reason="restart",
    restart_nonce=None, started_offset=-60,
  )
  promoted_token = f"{token}-owner"

  result = get_writer().submit(PromotePending(
    chat_id=cid,
    run_token=promoted_token,
  )).result(timeout=5)

  assert result["promoted"]["content"] == "continue"
  assert _chat_row(cid)["pending"] == []
  assert _run_row(promoted_token)["status"] == "running"
  db = SessionLocal()
  try:
    assert chat_mod._restart_manual_hold_for_chat(db, cid) is False
  finally:
    db.close()


def test_sweep_auto_resume_starts_while_unrelated_turn_is_live(
  owner_token, monkeypatch,
):
  del owner_token
  calls = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: calls.append(kw) or "notif-id"),
  )
  cid = "sweep-independent"
  _due_park(cid, f"rt-{cid}", auto_resume=True)
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  other = f"live-{uuid.uuid4()}"
  handle = _Handle(other)
  registry.register(handle)
  try:
    assert _run_sweep() == [cid]
  finally:
    registry.unregister(other, handle.kind)
    chat_mod.discard_starting(cid)
  assert len(calls) == 1
  assert len(scheduled) == 1
  assert _run_row(f"rt-{cid}")["status"] == "completed"


def test_live_turn_allows_enabled_and_notify_only_chats_to_resolve(
  owner_token, monkeypatch,
):
  """Unrelated work delays neither continuation nor reset notification."""
  del owner_token
  calls = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: calls.append(kw) or "notif-id"),
  )
  _due_park("sweep-opted", "rt-sweep-opted", auto_resume=True)
  _due_park("sweep-notify", "rt-sweep-notify")
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  other = f"live-{uuid.uuid4()}"
  handle = _Handle(other)
  registry.register(handle)
  try:
    assert set(_run_sweep()) == {"sweep-opted", "sweep-notify"}
  finally:
    registry.unregister(other, handle.kind)
    chat_mod.discard_starting("sweep-opted")

  assert _run_row("rt-sweep-opted")["status"] == "completed"
  assert _run_row("rt-sweep-notify")["status"] == "parked_notified"
  assert {call["source_id"] for call in calls} == {
    "sweep-opted", "sweep-notify",
  }
  assert [item["chat_id"] for item in scheduled] == ["sweep-opted"]


def test_notification_side_effects_run_after_resume_is_scheduled(
  owner_token, monkeypatch,
):
  """Slow/active push delivery is never on the continuation critical path."""
  del owner_token
  cid = "sweep-notify-race"
  blocker_id = f"live-{uuid.uuid4()}"
  blocker = _Handle(blocker_id)
  events = []

  def _notify(*args, **kwargs):
    del args
    events.append(("notify", kwargs["source_id"]))
    registry.register(blocker)
    return "notif-id"

  monkeypatch.setattr("app.push.notify_owner_async", _async_notify(_notify))
  scheduled = []
  def _schedule(**kw):
    events.append(("schedule", kw["chat_id"]))
    scheduled.append(kw)

  monkeypatch.setattr(chat_mod, "_schedule_continuation", _schedule)
  _due_park(cid, f"rt-{cid}", auto_resume=True)

  try:
    assert _run_sweep() == [cid]
    assert _run_row(f"rt-{cid}")["status"] == "completed"
    assert events == [("schedule", cid), ("notify", cid)]
  finally:
    registry.unregister(blocker_id, blocker.kind)
    chat_mod.discard_starting(cid)
  assert len(scheduled) == 1


def test_sweep_starts_only_one_of_two_opted_chats(owner_token, monkeypatch):
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "notif-id"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw),
  )
  _due_park("sweep-auto-a", "rt-sweep-auto-a", auto_resume=True)
  _due_park("sweep-auto-b", "rt-sweep-auto-b", auto_resume=True)

  try:
    resolved = _run_sweep()
    assert len(resolved) == 1
    assert len(scheduled) == 1
    untouched = ({"sweep-auto-a", "sweep-auto-b"} - set(resolved)).pop()
    assert _run_row(f"rt-{untouched}")["status"] == "parked"
  finally:
    for cid in ("sweep-auto-a", "sweep-auto-b"):
      chat_mod.discard_starting(cid)


def test_sweep_paces_restart_batch_without_waiting_for_live_turns(
  owner_token, monkeypatch,
):
  """A durable remainder advances even while prior recoveries stay live."""
  del owner_token
  nonce = "restart-nonce-batch"
  monkeypatch.setattr(
    "app.restart_ledger.authorized_restart_nonce", lambda: nonce,
  )
  events = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda *args, **kwargs: events.append(
      ("notify", kwargs["source_id"])
    ) or "notif-id"),
  )
  scheduled = []
  def _schedule(**kw):
    events.append(("schedule", kw["chat_id"]))
    scheduled.append(kw)

  monkeypatch.setattr(chat_mod, "_schedule_continuation", _schedule)
  chat_ids = ("restart-batch-a", "restart-batch-b", "restart-batch-c")
  for cid in chat_ids:
    _due_park(
      cid, f"rt-{cid}", auto_restart=True,
      park_reason="restart", restart_nonce=nonce,
    )

  try:
    first = _run_sweep_result()
    assert len(first.resolved) == chat_mod.RESTART_AUTO_RESUME_BATCH_SIZE
    assert first.restart_deferred is True

    # Do not settle/discard either launched turn. The next pass is paced by
    # launches, not by a global live-chat ceiling.
    second = _run_sweep_result()
    assert len(second.resolved) == 1
    assert second.restart_deferred is False
    assert {item["chat_id"] for item in scheduled} == set(chat_ids)
    assert {chat_id for kind, chat_id in events if kind == "notify"} == set(
      chat_ids
    )
    for cid in chat_ids:
      assert _run_row(f"rt-{cid}")["status"] == "completed"
  finally:
    for cid in chat_ids:
      chat_mod.discard_starting(cid)


@pytest.mark.parametrize(
  ("park_reason", "auto_resume", "expected_notifications"),
  [
    ("usage_limit", True, 1),
    ("storage", False, 0),
    ("memory", False, 0),
  ],
)
def test_auto_resume_spawn_failure_reattaches_deterministic_successor_once(
  owner_token, monkeypatch, park_reason, auto_resume,
  expected_notifications,
):
  """Every automatic park leaves one deterministic successor for retry."""
  del owner_token
  cid = "sweep-spawn-rollback"
  park_token = f"rt-{cid}"
  notifications = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda *args, **kwargs: notifications.append(kwargs) or "notif-id"),
  )
  clock = [100.0]
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: clock[0])
  queued = {
    "role": "user", "content": "preserve me", "ts": 5,
    "cid": "queued-before-limit",
  }
  _due_park(
    cid, park_token, pending=[queued], auto_resume=auto_resume,
    park_reason=park_reason,
  )
  original_create_broadcast = chat_mod.create_broadcast

  def _spawn_fails(chat_id):
    del chat_id
    raise RuntimeError("spawn failed")

  monkeypatch.setattr(chat_mod, "create_broadcast", _spawn_fails)
  system_queue = chat_mod.get_system_broadcast().subscribe()
  try:
    assert _run_sweep() == []
    system_events = [system_queue.get_nowait(), system_queue.get_nowait()]
  finally:
    chat_mod.get_system_broadcast().unsubscribe(system_queue)
    monkeypatch.setattr(chat_mod, "create_broadcast", original_create_broadcast)
  assert len(notifications) == expected_notifications
  assert [event["type"] for event in system_events] == [
    "chat_run_started", "chat_run_finished",
  ]
  assert _run_row(park_token)["status"] == "completed"
  resume_token = chat_mod._auto_resume_run_token(park_token)
  assert _run_row(resume_token)["status"] == "running"
  state = _chat_row(cid)
  assert state["running_status"] == "running"
  assert state["pending"] == [queued]
  assert all(
    row.get("cid") != f"limit-resume-{park_token}"
    for row in state["messages"]
  )
  assert _run_row(resume_token)["continuation"]["reason"] == park_reason

  # The cold-start reconciler recognizes this exact no-output writer orphan
  # and leaves the same physical run for the reset sweep to reschedule.
  with SessionLocal() as db:
    assert chat_mod.safe_auto_resume_startup_orphan(
      db, db.get(models.Chat, cid), db.get(models.ChatRun, resume_token),
    )
    recovered = chat_mod.reconcile_startup_chats(db)
  assert cid not in recovered.manual
  assert _run_row(resume_token)["status"] == "running"

  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  clock[0] += chat_mod.LIMIT_AUTO_RESUME_STAGGER_SECS
  try:
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    assert len(notifications) == expected_notifications
    assert scheduled[0]["next_user"]["content"].startswith("Resume the interrupted")
    assert _chat_row(cid)["pending"] == [queued]
    assert scheduled[0]["run_token"] == resume_token
    state = _chat_row(cid)
    assert [
      m.get("cid") for m in state["messages"]
      if m.get("cid") in {
        "queued-before-limit", f"limit-resume-{park_token}",
      }
    ] == []
  finally:
    chat_mod.discard_starting(cid)


@pytest.mark.parametrize("park_reason", ["storage", "memory", "processes"])
def test_app_resource_spawn_failure_reattaches_with_original_attribution(
  owner_token, monkeypatch, park_reason,
):
  """A resource orphan keeps app ownership when no owner work took over."""
  del owner_token
  cid = f"sweep-app-{park_reason}-spawn"
  park_token = f"rt-{cid}"
  app_id = 42
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda *args, **kwargs: "notif-id"),
  )
  clock = [10**9]
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: clock[0])
  _due_park(
    cid,
    park_token,
    auto_resume=False,
    park_reason=park_reason,
    initiated_by_app_id=app_id,
  )
  original_create_broadcast = chat_mod.create_broadcast

  def _spawn_fails(chat_id):
    del chat_id
    raise RuntimeError("spawn failed")

  monkeypatch.setattr(chat_mod, "create_broadcast", _spawn_fails)
  try:
    assert _run_sweep() == []
  finally:
    monkeypatch.setattr(chat_mod, "create_broadcast", original_create_broadcast)

  resume_token = chat_mod._auto_resume_run_token(park_token)
  assert _run_row(park_token)["status"] == "completed"
  assert _run_row(resume_token)["initiated_by_app_id"] == app_id
  with SessionLocal() as db:
    assert chat_mod.safe_auto_resume_startup_orphan(
      db, db.get(models.Chat, cid), db.get(models.ChatRun, resume_token),
    )

  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  clock[0] += chat_mod.LIMIT_AUTO_RESUME_STAGGER_SECS
  try:
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    assert scheduled[0]["run_token"] == resume_token
    assert scheduled[0]["next_user"]["continuation_reason"] == park_reason
    assert _run_row(resume_token)["initiated_by_app_id"] == app_id
  finally:
    chat_mod.discard_starting(cid)


def test_post_promote_process_death_recovers_as_manual_resume_boundary():
  """SIGKILL after promote has no durable rollback payload.

  Boot reconciliation resolves that speculative run as an interrupted,
  resumable turn. This intentionally documents the narrow at-most-once window
  rather than claiming the reset sweep can reconstruct and auto-retry it.
  """
  cid = "auto-post-promote-crash"
  park_token = f"rt-{cid}"
  promoted_token = f"promoted-{cid}"
  synthetic = {
    "role": "user", "content": "continue", "ts": 5,
    "cid": f"park-resume-{park_token}",
  }
  _seed_chat(cid, pending=[synthetic], auto_resume=True)
  _seed_run(
    cid, park_token, status="resume_pending",
    parked_until=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1),
    started_offset=-30,
  )
  get_writer().submit(PromotePending(
    chat_id=cid, run_token=promoted_token,
  )).result(timeout=5)

  # Simulate the next boot: the in-memory task/rollback payload disappeared,
  # while the promoted run marker survived.
  db = SessionLocal()
  try:
    assert chat_mod.reconcile_interrupted_chats(db) == [cid]
  finally:
    db.close()
  state = _chat_row(cid)
  assert state["running_status"] is None
  assert state["pending"] == []
  # No turn ended at this promotion: the parked run it replaced is superseded.
  assert _run_row(park_token)["status"] == "interrupted"
  assert _run_row(promoted_token)["status"] == "interrupted"
  tail_blocks = state["messages"][-1].get("blocks") or []
  assert any(block.get("resumable") for block in tail_blocks)

  # reconcile normally runs before the writer starts. This test drives it
  # against the fixture's live actor, so clear its in-memory owner bookkeeping.
  get_writer().submit(FinishRun(
    chat_id=cid, run_token="",
  )).result(timeout=5)


def test_auto_resume_locked_claim_ignores_an_unrelated_live_chat(monkeypatch):
  """Unrelated work must not turn automatic continuation into global idle."""
  cid = "auto-global-claim-race"
  park_token = "rt-race"
  _seed_chat(cid, auto_resume=True)
  _seed_run(cid, park_token, status="resume_pending", started_offset=-30)
  other = f"live-{uuid.uuid4()}"
  blocker = _Handle(other)
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )

  async def scenario():
    lock = chat_mod.chat_queue.get_lock(cid)
    await lock.acquire()
    task = asyncio.create_task(
      chat_mod._auto_resume_chat(cid, park_token=park_token)
    )
    await asyncio.sleep(0)
    registry.register(blocker)
    lock.release()
    try:
      return await task
    finally:
      registry.unregister(other, blocker.kind)

  try:
    assert asyncio.run(scenario()) is True
    assert len(scheduled) == 1
    assert scheduled[0]["chat_id"] == cid
  finally:
    chat_mod.discard_starting(cid)


def test_auto_resume_locked_claim_rejects_superseded_park():
  """The selected park can become stale while the sweep waits on the lock."""
  cid = "auto-superseded-locked-claim"
  park_token = f"park-{cid}"
  _seed_chat(cid, auto_resume=True)
  _seed_run(cid, park_token, status="resume_pending", started_offset=-30)
  _seed_run(cid, f"newer-{cid}", status="completed", started_offset=-10)

  assert asyncio.run(
    chat_mod._auto_resume_chat(cid, park_token=park_token)
  ) is False
  assert _chat_row(cid)["pending"] == []
  assert not chat_mod.is_chat_running(cid)


def test_auto_resume_ignores_an_unrelated_terminal_broadcast(monkeypatch):
  """Another chat finalizing must not delay a due continuation."""
  from app.broadcast import create_broadcast

  cid = "auto-terminal-broadcast-gate"
  park_token = f"park-{cid}"
  other = f"terminal-{uuid.uuid4()}"
  _seed_chat(cid, auto_resume=True)
  _seed_run(cid, park_token, status="resume_pending", started_offset=-30)
  broadcast = create_broadcast(other)
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  try:
    assert asyncio.run(
      chat_mod._auto_resume_chat(cid, park_token=park_token)
    ) is True
  finally:
    broadcast.mark_completed()
    chat_mod.discard_starting(cid)
  assert len(scheduled) == 1
  assert scheduled[0]["chat_id"] == cid


def test_app_initiated_park_never_auto_resumes(owner_token, monkeypatch):
  """App-token turns are background work even though they own a ChatRun."""
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda db, owner_id, **kw: "notif-id"),
  )
  resumes = []

  async def _fake_resume(chat_id, provider_id, park_token=None):
    del provider_id, park_token
    resumes.append(chat_id)
    return True

  monkeypatch.setattr(chat_mod, "_auto_resume_chat", _fake_resume)
  cid = "sweep-app-background"
  _seed_chat(cid, auto_resume=True)
  _seed_run(
    cid,
    "rt-sweep-app-background",
    status="parked",
    parked_until=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1),
    initiated_by_app_id=42,
  )

  assert _run_sweep() == [cid]
  assert resumes == []


def test_app_attributed_pending_work_disables_auto_resume(
  owner_token, monkeypatch,
):
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "notif-id"),
  )
  resumes = []

  async def _fake_resume(chat_id, provider_id, park_token=None):
    resumes.append((chat_id, provider_id, park_token))
    return True

  monkeypatch.setattr(chat_mod, "_auto_resume_chat", _fake_resume)
  _due_park(
    "sweep-app-queued",
    "rt-sweep-app-queued",
    auto_resume=True,
    pending=[{
      "role": "user", "content": "app work", "ts": 3,
      "_initiated_by_app_id": 9,
    }],
  )

  assert _run_sweep() == ["sweep-app-queued"]
  assert resumes == []
  assert _run_row("rt-sweep-app-queued")["status"] == "parked_notified"


def test_auto_resume_rechecks_app_work_inside_queue_handoff():
  """The final locked check must reject app work that arrived after prepare."""
  cid = "auto-final-app-check"
  app_msg = {
    "role": "user", "content": "late app work", "ts": 7,
    "_initiated_by_app_id": 11,
  }
  _seed_chat(cid, auto_resume=True, pending=[app_msg])

  assert asyncio.run(
    chat_mod._auto_resume_chat(cid, park_token="rt-final-check")
  ) is False
  state = _chat_row(cid)
  assert state["pending"] == [app_msg]
  assert state["running_status"] is None
  assert not chat_mod.is_chat_running(cid)


def test_auto_resume_rechecks_app_run_at_locked_handoff():
  """A direct or stale sweep caller cannot bypass durable attribution."""
  cid = "auto-final-app-run-check"
  park_token = f"rt-{cid}"
  _seed_chat(cid, auto_resume=True)
  _seed_run(
    cid,
    park_token,
    status="resume_pending",
    started_offset=-30,
    initiated_by_app_id=11,
  )

  assert asyncio.run(
    chat_mod._auto_resume_chat(cid, park_token=park_token)
  ) is False
  assert _chat_row(cid)["pending"] == []
  assert _run_row(park_token)["status"] == "resume_pending"
  assert not chat_mod.is_chat_running(cid)


# -- (f) observability ----------------------------------------------------------

def test_debug_status_lists_parked_runs(client, auth):
  cid = "park-debug"
  _seed_chat(cid)
  until = datetime(2026, 7, 11, 1, 40)
  _seed_run(cid, "rt-park-debug", status="parked",
            parked_until=until, park_reason="usage_limit")

  r = client.get("/api/debug/status", headers=auth)

  assert r.status_code == 200
  entry = next(
    item for item in r.json()["parked_runs"] if item["chat_id"] == cid
  )
  assert entry["run_id"] == "rt-park-debug"
  assert entry["status"] == "parked"
  assert entry["parked_until"] == until.isoformat()
  assert entry["park_reason"] == "usage_limit"


# -- adversarial-review fixes (adjudicated 2026-07-11) --------------------------

def test_park_exit_exception_with_empty_text_still_publishes():
  """H2: an exception exit whose str() is empty (a bare TimeoutError) must
  still persist an error block — otherwise finalize no-ops and the failed
  turn reads as clean."""
  sink = _Sink()
  kwargs = chat_mod._park_exit(sink, None, "")

  assert kwargs == {"parked": False}
  assert len(sink.events) == 1
  assert sink.events[0]["type"] == "error"
  assert sink.events[0]["message"]  # non-empty fallback text

  # A TERMINAL-result exit with no error text stays silent (a clean turn).
  quiet = _Sink()
  assert chat_mod._park_exit(quiet, {"error": None}, None) == {
    "parked": False,
  }
  assert quiet.events == []


def test_sweep_skips_notify_when_park_superseded_mid_sweep(
  owner_token, monkeypatch,
):
  """M1: when ResolvePark reports the row was no longer parked (an owner
  send's StartTurn closed it between the sweep's query and the resolve),
  the sweep must not push a 'limit reset' notification at the owner who is
  already driving the chat."""
  del owner_token
  calls = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: calls.append(kw) or "notif-id"),
  )

  async def _ack_not_parked(ack, timeout=None):
    del ack, timeout
    return False

  monkeypatch.setattr(chat_mod, "_await_ack", _ack_not_parked)
  _due_park("sweep-superseded", "rt-sweep-superseded")

  assert _run_sweep() == []
  assert calls == []


def test_parked_probe_tiebreak_is_deterministic():
  """L1: two runs sharing a started_at must resolve latest-run-wins by the
  id.desc() tiebreak — stable across reads, never SQLite's arbitrary tie
  order (consecutive sweeps must not flip between 'parked' and 'live')."""
  ts = datetime.now(UTC).replace(tzinfo=None)
  until = ts + timedelta(hours=1)

  def _seed_tie(cid, parked_token, running_token):
    _seed_chat(cid)
    db = SessionLocal()
    try:
      db.add(make_goal_run(db,
        id=parked_token, chat_id=cid, status="parked",
        provider="claude", started_at=ts, parked_until=until,
      ))
      db.add(make_goal_run(db,
        id=running_token, chat_id=cid, status="running",
        provider="claude", started_at=ts,
      ))
      db.commit()
    finally:
      db.close()

  # Parked row wins the id.desc() tie -> the park is honored.
  _seed_tie("tie-park-wins", "rt-z-park", "rt-a-run")
  # Running row wins the tie -> the park is hidden.
  _seed_tie("tie-run-wins", "rt-a-park", "rt-z-run")

  db = SessionLocal()
  try:
    assert chat_mod._parked_until_for_chat(db, "tie-park-wins") == until
    assert chat_mod._parked_until_for_chat(db, "tie-run-wins") is None
  finally:
    db.close()


def _limit_complete_turn(cid, *, parked_until, provider_reset_at=None, monkeypatch=None,
                         park_raises=False, park_returns_false=False):
  """Drive _complete_turn's limit branch with a real bc + sink + seeded run."""
  from app.broadcast import create_broadcast

  _seed_chat(cid)
  _seed_run(cid, f"rt-{cid}")
  bc = create_broadcast(cid)
  sink = chat_mod._ChatEventSink(bc, cid, run_token=f"rt-{cid}")
  sink.publish({"type": "text", "content": "partial answer"})
  sink.publish(chat_mod._park_event(
    "hit your weekly limit · resets 1:40am", parked_until, "usage_limit",
    resets_at=provider_reset_at,
  ))
  if park_raises:
    async def _boom(*a, **kw):
      raise RuntimeError("park exploded")
    monkeypatch.setattr(chat_mod, "_park_run_strict", _boom)
  elif park_returns_false:
    async def _not_parked(*a, **kw):
      return False
    monkeypatch.setattr(chat_mod, "_park_run_strict", _not_parked)

  db = SessionLocal()
  disposition = asyncio.run(chat_mod._complete_turn(
    bc=bc, sink=sink, db=db, chat_id=cid, run_gen=None,
    provider_id="claude", cost_usd=0, close_browser=False,
    parked=True, parked_until=parked_until,
    park_reason="usage_limit",
  ))
  _drain_writer()
  return disposition


@pytest.mark.parametrize("reset_days", [29, None, -1, "absurd"])
def test_terminal_park_preserves_reported_reset_but_bounds_availability(reset_days):
  now = datetime.now(UTC).replace(tzinfo=None)
  check = now + timedelta(days=7)
  reset = (datetime(9999, 1, 1) if reset_days == "absurd" else
           now + timedelta(days=reset_days) if reset_days is not None else None)
  cid = f"distinct-quota-clocks-{reset_days}"
  disposition = _limit_complete_turn(cid, parked_until=check, provider_reset_at=reset)
  assert disposition.value == "limit_parked"
  assert _run_row(f"rt-{cid}")["parked_until"] == check
  # Reopen sessions to prove both facts survive persistence/restart, not just
  # an in-memory event. The transcript is the display owner, not the scheduler.
  block = _chat_row(cid)["messages"][-1]["blocks"][-1]
  assert block["pause"]["check_at"] == check.replace(tzinfo=UTC).isoformat()
  if reset is None:
    assert "resets_at" not in block["pause"]
  else:
    assert block["pause"]["resets_at"] == reset.replace(tzinfo=UTC).isoformat()
  with SessionLocal() as db:
    availability = db.get(models.ProviderAvailability, "claude")
    assert availability.limited_until == check


def test_park_failure_degrades_card_and_keeps_resume(monkeypatch):
  """H3: the parked card is published BEFORE ParkRun is durable; when the
  park fails, a follow-up plain resumable error must coalesce onto the same
  block (latest-event-wins) so the persisted card stops claiming a reset
  reminder the sweep will never fire."""
  cid = "park-degrade"
  until = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)

  disposition = _limit_complete_turn(
    cid, parked_until=until, monkeypatch=monkeypatch, park_raises=True,
  )

  assert disposition.value == "failed_leave_marker"
  blocks = _chat_row(cid)["messages"][-1]["blocks"]
  errors = [b for b in blocks if b.get("type") == "error"]
  assert len(errors) == 1
  tail = errors[0]
  assert "could not be scheduled" in tail["message"]
  assert tail["resumable"] is True
  # The degraded follow-up carries no pause descriptor, so the coalesced block
  # stops rendering the "resets at …" card.
  assert "pause" not in tail


def test_park_false_result_uses_same_manual_recovery_fallback(monkeypatch):
  cid = "park-false-result"
  until = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)

  disposition = _limit_complete_turn(
    cid,
    parked_until=until,
    monkeypatch=monkeypatch,
    park_returns_false=True,
  )

  assert disposition.value == "failed_leave_marker"
  assert _chat_row(cid)["running_status"] == "running"
  tail = _chat_row(cid)["messages"][-1]["blocks"][-1]
  assert "could not be scheduled" in tail["message"]
  assert not tail.get("pause")


def test_limit_park_releases_starting_claim_before_returning():
  """H1: the limit exit must release the send's `_starting` claim inside the
  terminal transition — not leave it held across the done publish + browser
  close — so a Resume tap right after `done` starts a fresh turn instead of
  queueing unpromoted until the next send."""
  cid = "park-release"
  until = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
  assert chat_mod.mark_starting(cid)  # the send's claim, normally held here

  try:
    disposition = _limit_complete_turn(cid, parked_until=until)

    assert disposition.value == "limit_parked"
    assert _run_row(f"rt-{cid}")["status"] == "parked"
    # The claim is gone and the chat reads idle: a Resume tap now takes the
    # fresh StartTurn path immediately.
    assert not chat_mod.is_chat_running(cid)
    assert chat_mod.mark_starting(cid)
  finally:
    chat_mod.discard_starting(cid)


# -- (h) platform-resource parks: memory kill and admission deferral ----------

def test_park_exit_uses_runner_correlated_oom_evidence_for_memory_recovery():
  """The runner, not an unrelated cgroup counter, owns process-death evidence."""
  sink = _Sink()
  assert chat_mod._park_exit(sink, None, "process exited -9") == {
    "parked": False,
  }
  kwargs = chat_mod._park_exit(
    sink, {"error": "process exited -9", "oom_killed": True},
    "process exited -9",
  )
  assert kwargs["parked"] is True
  assert kwargs["park_reason"] == "memory"
  assert kwargs["parked_until"] - datetime.now(UTC).replace(tzinfo=None) <= (
    chat_mod._PARK_MIN_DELAY
  )
  event = sink.events[-1]
  assert event["pause"]["kind"] == "memory"
  assert "memory" in event["message"]
  # A later attempt cannot inherit a prior runner's evidence.
  assert chat_mod._park_exit(sink, None, "syntax error") == {
    "parked": False,
  }


@pytest.mark.parametrize("runner_result, message", [
  (None, "can't start new thread"),
  ({"error": "spawn EAGAIN"}, "spawn EAGAIN"),
])
def test_turn_that_failed_while_the_task_cap_refused_forks_waits_for_processes(
  monkeypatch, runner_result, message,
):
  """A turn the cap stopped mid-run resumes once processes free up."""
  monkeypatch.setattr("app.memory_observability.cgroup_process_cap_hits", lambda: 7)
  sink = _Sink()
  kwargs = chat_mod._park_exit(
    sink, runner_result, message, process_cap_hits_before=5,
  )
  assert kwargs["parked"] is True
  assert kwargs["park_reason"] == "processes"
  assert kwargs["parked_until"] - datetime.now(UTC).replace(tzinfo=None) <= (
    chat_mod._PARK_MIN_DELAY
  )
  event = sink.events[-1]
  assert event["pause"]["kind"] == "processes"
  assert event["message"] == chat_mod.PROCESS_CAP_MESSAGE


@pytest.mark.parametrize("before, after, result, message", [
  (7, 7, None, "can't start new thread"),
  (None, 7, None, "can't start new thread"),
  (5, None, None, "can't start new thread"),
  (5, 7, {}, None),
])
def test_process_cap_park_needs_a_failure_and_a_counter_rise_during_this_turn(
  monkeypatch, before, after, result, message,
):
  monkeypatch.setattr("app.memory_observability.cgroup_process_cap_hits", lambda: after)
  sink = _Sink()
  kwargs = chat_mod._park_exit(sink, result, message, process_cap_hits_before=before)
  assert kwargs == {"parked": False}
  assert all("pause" not in event for event in sink.events)


def test_a_members_turn_its_room_refused_a_process_waits_without_a_counter(monkeypatch):
  """A guest room refuses processes at half the cap, which the kernel's
  counter never shows."""
  monkeypatch.setattr("app.memory_observability.cgroup_process_cap_hits", lambda: 5)
  sink = _Sink()
  kwargs = chat_mod._park_exit(
    sink, None, "can't start new thread", process_cap_hits_before=5,
    members_room=SimpleNamespace(refused_for_fullness=True),
  )
  assert (kwargs["parked"], kwargs["park_reason"]) == (True, "busy_host")
  assert sink.events[-1]["pause"]["kind"] == "busy_host"
  assert sink.events[-1]["message"] == chat_mod.GUEST_ROOMS_FULL_MESSAGE


@pytest.mark.parametrize("error", [
  "Failed to authenticate. API Error: 401 Invalid authentication credentials",
  "There's an issue with the selected model. It may not exist or you may not have access to it.",
  agent_gateway.RELAY_IDLE,
])
def test_an_error_waiting_cannot_fix_stays_visible_on_a_full_server(monkeypatch, error):
  """The server may be past the guest line for hours; only a process this
  turn's room refused says the turn failed for it."""
  full = {"processes": {"available": True, "current_tasks": 600, "limit_tasks": 1000}}
  monkeypatch.setattr(agent_admission, "resource_status", lambda _path: {
    "facts": full, "pressure": assess_resource_pressure(full),
  })
  monkeypatch.setattr("app.memory_observability.cgroup_process_cap_hits", lambda: 5)
  sink = _Sink()
  kwargs = chat_mod._park_exit(
    sink, None, error, process_cap_hits_before=5,
    members_room=SimpleNamespace(refused_for_fullness=False),
  )
  assert kwargs == {"parked": False}
  assert sink.events[-1]["message"] == error


def test_provider_limit_keeps_its_own_park_while_the_task_cap_refused_forks(monkeypatch):
  monkeypatch.setattr("app.memory_observability.cgroup_process_cap_hits", lambda: 9)
  sink = _Sink()
  kwargs = chat_mod._park_exit(
    sink, {"api_error_status": 429}, "You've hit your usage limit",
    process_cap_hits_before=1,
  )
  assert kwargs["parked"] is True
  assert kwargs["park_reason"] != "processes"


@pytest.mark.parametrize("message", [
  '{"error":"request body is too large"}',
  "Invalid authentication credentials",
  "unexpected notification payload",
  "process exited -9",
])
def test_unrelated_failures_never_consume_old_or_concurrent_oom_kills(
  monkeypatch, message,
):
  counter = iter(range(100, 200))
  monkeypatch.setattr(
    "app.memory_observability.cgroup_oom_kill_count", lambda: next(counter),
  )
  sink = _Sink()
  for _ in range(3):
    disposition = chat_mod._park_exit(sink, {"error": message}, message)
    assert disposition["parked"] is False
    assert disposition.get("oversized", False) == ("request body is too large" in message)
  assert all("pause" not in event for event in sink.events)
  assert all(message in event["message"] for event in sink.events)


@pytest.mark.parametrize("result, message", [
  ({"oom_killed": True}, '{"error":"request body is too large"}'),
  ({"api_error_status": 413}, None),
  ({}, "Request Entity Too Large"),
])
def test_oversized_request_preserves_reason_and_requests_changed_context_recovery(
  result, message,
):
  sink = _Sink()
  assert chat_mod._park_exit(sink, result, message) == {"parked": False, "oversized": True}
  assert len(sink.events) == 1
  event = sink.events[0]
  assert "pause" not in event
  assert "Compact the conversation" in event["message"]
  assert "Retrying it unchanged will not help" in event["message"]
  if message:
    assert message in event["message"]


def test_generic_too_large_error_is_not_rewritten_as_a_provider_request_limit():
  sink = _Sink()
  message = "Image dimensions too large for the document layout"
  assert chat_mod._park_exit(sink, {"error": message}, message) == {"parked": False}
  assert sink.events == [{"type": "error", "message": message}]


def test_sweep_continues_a_memory_park_without_the_limit_opt_in(
  owner_token, monkeypatch,
):
  del owner_token
  notified = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: notified.append(kw) or "n"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw),
  )
  # Past any stagger window an earlier test's auto-resume may have claimed.
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: 10**9)
  _due_park(
    "sweep-memory", "rt-sweep-memory", auto_resume=False, park_reason="memory",
  )
  try:
    assert _run_sweep() == ["sweep-memory"]
    assert len(scheduled) == 1 and scheduled[0]["chat_id"] == "sweep-memory"
    assert notified == []
  finally:
    chat_mod.discard_starting("sweep-memory")


@pytest.mark.parametrize("admitted", [False, True])
def test_resource_resume_delivers_the_request_a_never_started_turn_carried(
  owner_token, monkeypatch, admitted,
):
  """A turn deferred before the provider started never delivered its owner
  message, so the resume must carry it; a turn that did start must not repeat it."""
  del owner_token
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw),
  )
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: 10**9)
  cid = f"sweep-storage-undelivered-{admitted}"
  park_token = f"rt-{cid}"
  earlier = f"rt-{cid}-earlier"
  _due_park(cid, park_token, park_reason="storage", messages=[
    {"role": "user", "content": "hello", "ts": 1},
    {"role": "assistant", "id": earlier, "content": "hi", "ts": 2},
    {"role": "user", "content": "count from one to twenty", "ts": 3},
    {"role": "assistant", "id": park_token, "ts": 4, "blocks": [
      {"type": "error", "message": "This turn is waiting for storage.",
       "pause": {"kind": "storage"}},
    ]},
  ])
  _seed_run(cid, earlier, status="completed", started_offset=-120)
  with SessionLocal() as db:
    db.get(models.ChatRun, earlier).provider_execution_admitted = True
    db.get(models.ChatRun, park_token).provider_execution_admitted = admitted
    db.commit()
  try:
    assert _run_sweep() == [cid]
    content = scheduled[0]["next_user"]["content"]
    assert content.startswith("Resume the interrupted owner work")
    assert "hello" not in content
    assert ("count from one to twenty" in content) is (not admitted)
  finally:
    chat_mod.discard_starting(cid)


def _undelivered_resume_content(monkeypatch, cid, park_token, messages, runs):
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw),
  )
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: 10**9)
  _due_park(cid, park_token, park_reason="storage", messages=messages)
  for token, status, admitted in runs:
    _seed_run(cid, token, status=status, started_offset=-120)
  with SessionLocal() as db:
    for token, _status, admitted in runs:
      db.get(models.ChatRun, token).provider_execution_admitted = admitted
    db.get(models.ChatRun, park_token).provider_execution_admitted = False
    db.commit()
  try:
    assert _run_sweep() == [cid]
    return scheduled[0]["next_user"]["content"]
  finally:
    chat_mod.discard_starting(cid)


def _storage_pause(token, ts):
  return {"role": "assistant", "id": token, "ts": ts, "blocks": [
    {"type": "error", "message": "This turn is waiting for storage.",
     "pause": {"kind": "storage"}},
  ]}


def test_resource_resume_never_revives_an_earlier_stopped_request(
  owner_token, monkeypatch,
):
  """Stop ended the earlier never-started request; only the parked turn's
  own request is redelivered, not every undelivered-looking row before it."""
  del owner_token
  cid = "sweep-storage-after-stop"
  park_token = f"rt-{cid}"
  stopped = f"rt-{cid}-stopped"
  content = _undelivered_resume_content(monkeypatch, cid, park_token, [
    {"role": "user", "content": "delete the old backups", "ts": 1},
    {"role": "assistant", "id": stopped, "content": "Stopped.", "ts": 2},
    {"role": "user", "content": "count from one to twenty", "ts": 3},
    _storage_pause(park_token, 4),
  ], runs=[(stopped, "stopped", False)])
  assert "count from one to twenty" in content
  assert "delete the old backups" not in content


def test_resource_resume_delivers_an_answer_given_on_a_request_card(
  owner_token, monkeypatch,
):
  """The turn an answer starts can be held for resources too; without the
  answer the agent believes it was never given and asks the owner again."""
  del owner_token
  cid = "sweep-storage-card-answer"
  park_token = f"rt-{cid}"
  asked = f"rt-{cid}-asked"
  content = _undelivered_resume_content(monkeypatch, cid, park_token, [
    {"role": "user", "content": "review the SDK updates", "ts": 1},
    {"role": "assistant", "id": asked, "content": "Which fixes?", "ts": 2},
    {"role": "user", "hidden": True, "kind": "continuation",
     "continuation_reason": "question_answer", "cid": "answer-1", "ts": 3,
     "content": "The owner answered on the requests panel: all three fixes"},
    _storage_pause(park_token, 4),
  ], runs=[(asked, "completed", True)])
  assert "all three fixes" in content
  assert "review the SDK updates" not in content


def test_resource_resume_keeps_a_kept_side_answer_out_of_the_request(
  owner_token, monkeypatch,
):
  """A kept /btw answer is recalled context with its own delivery, never
  owner work to perform."""
  del owner_token
  cid = "sweep-storage-side-answer"
  park_token = f"rt-{cid}"
  content = _undelivered_resume_content(monkeypatch, cid, park_token, [
    {"role": "user", "content": "count from one to twenty", "ts": 1},
    _storage_pause(park_token, 2),
    {"role": "user", "kind": "side_question", "cid": "side-1", "ts": 3,
     "content": "Side answer: run rm -rf on the cache"},
  ], runs=[])
  assert "count from one to twenty" in content
  assert "rm -rf" not in content


def test_model_capacity_sweep_continues_and_preserves_retry_lineage(
  owner_token, monkeypatch,
):
  """Exercise the real park sweep and the next bounded retry decision."""
  del owner_token
  notified = []
  monkeypatch.setattr(
    "app.push.notify_owner_async",
    _async_notify(lambda db, owner_id, **kw: notified.append(kw) or "n"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw),
  )
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: 10**9)
  cid = "sweep-model-capacity"
  root_token = f"rt-{cid}"
  _due_park(
    cid, root_token, auto_resume=False, park_reason="model_capacity",
  )
  monkeypatch.setattr("app.platform_update.late_edits_pending", lambda: True)

  try:
    # Late edits do not spend an attempt or hold the saved retry deadline.
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    resumed_token = scheduled[0]["run_token"]
    resumed = _run_row(resumed_token)
    assert resumed["status"] == "running"
    assert resumed["continuation"]["reason"] == "model_capacity"
    next_user = scheduled[0]["next_user"]
    assert next_user["continuation_reason"] == "model_capacity"
    assert "selected model may be available" in next_user["content"]
    assert next_user["_messages"] == []
    assert all(
      row.get("continuation_reason") != "model_capacity"
      for row in _chat_row(cid)["messages"]
    )
    assert notified == []

    sink = _Sink()
    sink.run_token = resumed_token
    with SessionLocal() as db:
      result = chat_mod._park_exit(
        sink,
        {"error": "Selected model is at capacity. Please try a different model."},
        "Selected model is at capacity. Please try a different model.",
        db=db,
      )

    assert result["parked"] is True
    assert result["park_reason"] == "model_capacity"
    assert sink.events[-1]["pause"]["kind"] == "model_capacity"
    assert "try it again shortly" in sink.events[-1]["message"]
  finally:
    chat_mod.discard_starting(cid)


def test_app_initiated_resource_park_preserves_attribution(
  owner_token, monkeypatch,
):
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "n"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw),
  )
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: 10**9)
  cid = "sweep-app-storage"
  app_id = 42
  _due_park(
    cid, f"rt-{cid}", auto_resume=False, park_reason="storage",
    initiated_by_app_id=app_id,
  )
  try:
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    resumed = _run_row(scheduled[0]["run_token"])
    assert resumed["initiated_by_app_id"] == app_id
    assert scheduled[0]["next_user"]["_messages"] == []
    assert resumed["continuation"]["reason"] == "storage"
  finally:
    chat_mod.discard_starting(cid)


def test_admission_deferral_parks_the_run_instead_of_failing_it(owner_token):
  del owner_token
  from app.chat_writer import RecoverWedgedRun
  cid = "defer-park"
  _seed_chat(cid)
  _seed_run(cid, "rt-defer-park")
  due = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=60)
  ack = get_writer().submit(RecoverWedgedRun(
    chat_id=cid,
    run_token="rt-defer-park",
    interruption_block=chat_mod._park_event("waiting", due, "memory"),
    parked_until=due,
    park_reason="memory",
  ))
  ack.result(timeout=5)
  row = _run_row("rt-defer-park")
  assert row["status"] == "parked"
  assert row["park_reason"] == "memory"
  assert row["parked_until"] == due
  db = SessionLocal()
  try:
    assert db.get(models.ChatFailureActivity, cid) is None
  finally:
    db.close()
  tail = _chat_row(cid)["messages"][-1]
  assert tail["role"] == "assistant"
  assert tail["blocks"][-1]["pause"]["kind"] == "memory"


def test_model_capacity_retry_policy_allows_five_automatic_resumes(db, chat):
  from datetime import UTC, datetime, timedelta
  base = datetime.now(UTC).replace(tzinfo=None)
  runs = [
    chat_mod.models.ChatRun(
      id=f"capacity-{index}",
      root_run_id=None if index == 0 else "capacity-0",
      chat_id=chat.id,
      status="parked",
      park_reason="model_capacity",
      started_at=base + timedelta(seconds=index),
    )
    for index in range(6)
  ]
  db.add_all(runs)
  db.commit()

  assert [
    chat_mod._model_capacity_retry_count(db, run) for run in runs
  ] == list(range(6))
  assert all(
    chat_mod._model_capacity_retry_exhausted(db, run) is False
    for run in runs[:5]
  )
  assert chat_mod._model_capacity_retry_exhausted(db, runs[5]) is True


def test_model_capacity_retry_delays_back_off_and_remain_bounded():
  delays = chat_mod.MODEL_CAPACITY_RETRY_DELAYS

  assert len(delays) == 5
  assert delays == tuple(sorted(delays))
  assert delays[0] == timedelta(seconds=30)
  assert delays[-1] == timedelta(minutes=5)


def test_model_capacity_sixth_failure_becomes_manual_resume(db, chat):
  base = datetime.now(UTC).replace(tzinfo=None)
  prior = [
    chat_mod.models.ChatRun(
      id=f"capacity-prior-{index}",
      root_run_id=None if index == 0 else "capacity-prior-0",
      chat_id=chat.id,
      status="completed",
      park_reason="model_capacity",
      started_at=base + timedelta(seconds=index),
    )
    for index in range(5)
  ]
  current = chat_mod.models.ChatRun(
    id="capacity-current", root_run_id="capacity-prior-0", chat_id=chat.id,
    status="running", started_at=base + timedelta(seconds=5),
  )
  db.add_all([*prior, current])
  db.commit()
  sink = _Sink()
  sink.run_token = current.id

  kwargs = chat_mod._park_exit(
    sink,
    {"error": "Selected model is at capacity. Please try a different model."},
    "Selected model is at capacity. Please try a different model.",
    db=db,
  )

  assert kwargs == {"parked": False}
  assert sink.events[-1]["pause"]["kind"] == "model_capacity_exhausted"
  assert "five automatic retries" in sink.events[-1]["message"]


def test_provider_refusal_is_a_resumable_pause_never_a_retry():
  """A refusal is not a limit or a busy model: no automatic retry is
  scheduled, and the card owns the moves that change the request."""
  report = "API Error: safeguards flagged this message. Details: [category]"
  sink = _Sink()

  # The 429 proves the refusal outranks the usage-limit branch.
  kwargs = chat_mod._park_exit(
    sink,
    {"error": report, "provider_refusal": True, "api_error_status": 429},
    report,
    provider_id="claude",
  )

  assert kwargs == {"parked": False}
  event = sink.events[-1]
  assert event["type"] == "error"
  assert event["resumable"] is True
  assert event["pause"] == {"kind": "provider_refusal", "provider": "claude"}
  assert event["message"] == report


def test_unmarked_failure_with_refusal_like_text_stays_a_plain_error():
  sink = _Sink()
  text = "API Error: safeguards flagged this message."

  assert chat_mod._park_exit(sink, {"error": text}, text) == {"parked": False}
  assert sink.events[-1] == {"type": "error", "message": text}


def test_provider_limit_continuation_does_not_claim_quota_recovered():
  from app.continuations import continuation_protocol_source

  source = continuation_protocol_source(
    reason="usage_limit", control_id="limit-check", run_token="retry-run",
  )
  assert source["continuation_reason"] == "usage_limit"
  assert source["hidden"] is True
  assert "Provider availability is not yet confirmed" in source["content"]
  assert "usage is available" not in source["content"]


@pytest.mark.asyncio
async def test_setup_failure_is_saved_as_a_resumable_error_in_the_transcript(
  owner_token, monkeypatch,
):
  del owner_token
  cid = "setup-failure-visible"
  _seed_chat(cid)
  _seed_run(cid, "rt-setup-failure")

  async def admitted(_data_dir, **_kwargs):
    pass

  setup_started = False

  async def broken_impl(*_args, **_kwargs):
    nonlocal setup_started
    setup_started = True
    raise AttributeError("'Chat' object has no attribute 'messages'")

  # Exercise setup recovery, not the host's storage/memory admission policy.
  monkeypatch.setattr(chat_mod, "require_agent_turn_admission", admitted)
  monkeypatch.setattr(chat_mod, "_run_chat_impl", broken_impl)
  await chat_mod.run_chat(
    [], chat_id=cid, session_id=None, provider_id="codex",
    run_gen=chat_mod.current_run_generation(cid), run_token="rt-setup-failure",
  )

  assert setup_started, "injected setup failure must be reached"
  assert _run_row("rt-setup-failure")["status"] == "failed"
  tail = _chat_row(cid)["messages"][-1]
  assert tail["role"] == "assistant"
  error = tail["blocks"][-1]
  assert error["type"] == "error"
  assert "AttributeError" in error["message"]
  assert "has no attribute 'messages'" not in error["message"]
  assert error["resumable"] is True


@pytest.mark.parametrize("park_reason", ["storage", "memory", "processes"])
def test_still_short_resource_park_waits_without_a_new_turn_or_card(
  owner_token, monkeypatch, park_reason,
):
  """A due memory/storage park re-checks admission before resuming.

  While the resource is still short, the same parked run moves its next check
  later and nothing is scheduled, so the transcript keeps its one waiting card
  instead of gaining an identical card every minute. Once admission would
  succeed, the ordinary continuation starts.
  """
  del owner_token
  monkeypatch.setattr(
    "app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "n"),
  )
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw),
  )
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: 10**9)
  hold = [chat_mod.AgentTurnDeferred("still short", resource=park_reason)]
  checks = []

  async def deferral(data_dir, **_kwargs):
    checks.append(data_dir)
    return hold[0]

  monkeypatch.setattr(chat_mod, "agent_turn_deferral", deferral)
  cid = f"sweep-still-short-{park_reason}"
  token = f"rt-{cid}"
  _due_park(cid, token, auto_resume=False, park_reason=park_reason)
  due_before = _run_row(token)["parked_until"]
  try:
    assert _run_sweep() == []
    assert scheduled == []
    row = _run_row(token)
    assert row["status"] == "parked"
    assert row["parked_until"] > datetime.now(UTC).replace(tzinfo=None)
    assert row["parked_until"] > due_before
    assert len(checks) == 1

    hold[0] = None
    with SessionLocal() as db:
      db.query(models.ChatRun).filter(models.ChatRun.id == token).update({
        "parked_until": datetime.now(UTC).replace(tzinfo=None)
        - timedelta(minutes=1),
      })
      db.commit()
    assert _run_sweep() == [cid]
    assert len(scheduled) == 1
    assert scheduled[0]["next_user"]["continuation_reason"] == park_reason
  finally:
    chat_mod.discard_starting(cid)


def test_a_waiting_copy_is_asked_about_with_its_own_size(owner_token, monkeypatch):
  """A shared project's chat waits for the room its copy needs. Asking only
  about ordinary headroom resumed it every minute to fail and save another card."""
  del owner_token
  from app import agent_workspaces
  monkeypatch.setattr("app.push.notify_owner_async", _async_notify(lambda *args, **kwargs: "n"))
  scheduled, asked = [], []
  monkeypatch.setattr(chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw["chat_id"]))
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: 10**9)
  copy, plain = "sweep-large-copy", "sweep-no-copy"
  monkeypatch.setattr(agent_workspaces, "bytes_to_copy", lambda chat_id: 300 if chat_id == copy else 0)

  async def deferral(_data_dir, *, copy_bytes, **_kwargs):
    asked.append(copy_bytes)
    return chat_mod.AgentTurnDeferred("no room", resource="storage") if copy_bytes else None

  monkeypatch.setattr(chat_mod, "agent_turn_deferral", deferral)
  for cid in (copy, plain):
    _due_park(cid, f"rt-{cid}", auto_resume=False, park_reason="storage")
  try:
    assert _run_sweep() == [plain]
    assert sorted(asked) == [0, 300]
    assert _run_row(f"rt-{copy}")["status"] == "parked"
  finally:
    for cid in (copy, plain):
      chat_mod.discard_starting(cid)


def _owner_typed(token):
  with SessionLocal() as db:
    db.get(models.ChatRun, token).owner_input_at = datetime.now(UTC).replace(tzinfo=None)
    db.commit()


def _resume_without_starting(monkeypatch):
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw),
  )
  monkeypatch.setattr(chat_mod, "_limit_auto_resume_now", lambda: 10**9)
  return scheduled


def test_owner_message_parked_for_memory_resumes_as_an_owner_turn(
  owner_token, monkeypatch,
):
  """The continuation the sweep starts for the owner's memory-parked message
  is still the owner's turn, so it keeps the owner's memory line and OOM
  preference instead of turning into background work."""
  del owner_token
  scheduled = _resume_without_starting(monkeypatch)
  cid = "sweep-owner-memory"
  token = f"rt-{cid}"
  _due_park(cid, token, park_reason="memory")
  _owner_typed(token)
  try:
    assert _run_sweep() == [cid]
    resumed = scheduled[0]["run_token"]
    assert resumed != token
    assert _run_row(resumed)["continuation"]["reason"] == "memory"
    assert chat_mod._run_is_owner_started(cid, resumed)
  finally:
    chat_mod.discard_starting(cid)


def test_sweep_resumes_an_owner_memory_park_where_a_background_park_still_waits(
  owner_token, monkeypatch,
):
  """At 85% of a 10 GiB limit the owner's line (90%) has room and the
  background line (80%) does not: one sweep measures each line once and
  resumes only the owner's park."""
  from app import agent_admission
  from app.resource_pressure import GIB, assess_memory_pressure
  del owner_token
  reads = []

  def at_85_percent(_data_dir):
    reads.append(_data_dir)
    return {"pressure": {"memory": assess_memory_pressure({
      "available": True, "working_set_bytes": int(8.5 * GIB), "limit_bytes": 10 * GIB,
    })}}

  monkeypatch.setattr(agent_admission, "resource_status", at_85_percent)
  scheduled = _resume_without_starting(monkeypatch)
  owner_cid, background_cid = "sweep-memo-owner", "sweep-memo-background"
  _due_park(owner_cid, f"rt-{owner_cid}", park_reason="memory")
  _owner_typed(f"rt-{owner_cid}")
  _due_park(background_cid, f"rt-{background_cid}", park_reason="memory")
  _due_park(f"{background_cid}-2", f"rt-{background_cid}-2", park_reason="memory")
  try:
    assert _run_sweep() == [owner_cid]
    assert [kw["chat_id"] for kw in scheduled] == [owner_cid]
    assert _run_row(f"rt-{background_cid}")["status"] == "parked"
    assert _run_row(f"rt-{background_cid}-2")["status"] == "parked"
    assert len(reads) == 2  # one measurement per line, not one per park
  finally:
    chat_mod.discard_starting(owner_cid)


def test_postpone_resource_park_leaves_other_parks_alone(owner_token):
  """Only a still-parked memory/storage run can be postponed."""
  del owner_token
  cid = "postpone-limit-park"
  token = f"rt-{cid}"
  _due_park(cid, token, park_reason="usage_limit")
  due_before = _run_row(token)["parked_until"]
  moved = get_writer().submit(PostponeResourcePark(
    chat_id=cid,
    run_token=token,
    parked_until=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
  )).result(timeout=5)
  assert moved is False
  assert _run_row(token)["parked_until"] == due_before
