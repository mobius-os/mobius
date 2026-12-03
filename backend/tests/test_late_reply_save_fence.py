"""A late terminal save keeps its reply but leaves a newer run's chat alone.

A run's `Finalize` can reach the writer after a newer run has started, or even
finished: a stopped turn's teardown that was still preparing its save when the
owner sent again. The save still writes the old run's own reply row. The
chat's live reply, active assistant identity, open question and helper
results belong to the newer run and must stay as they were.

A reply saved for the first time that late belongs where its run began, so a
reload shows each owner message followed by its own reply.

These cases drive the writer alone, with real commands.
"""
import time

from app import models
from app.database import SessionLocal
from tests.test_terminal_completion import _drain_actor, _load, _seed_chat


def _submit(command):
  from app.chat_writer import get_writer

  return get_writer().submit(command).result(timeout=5)


def _start(cid, token, text, ts=None):
  """Start `token` with an owner message stamped as a send stamps it now."""
  from app.chat_writer import StartTurn

  if ts is None:
    time.sleep(0.003)  # Keep this send's ms after the previous run's start.
    ts = int(time.time() * 1000)
  _submit(StartTurn(
    chat_id=cid, run_token=token, owner_input=True,
    user_msg={"role": "user", "content": text, "cid": f"{token}-cid", "ts": ts},
  ))


def _reply(token, text, *extra_blocks):
  return {
    "id": token, "role": "assistant",
    "blocks": [{"type": "text", "content": text}, *extra_blocks],
  }


def _surface(cid):
  with SessionLocal() as db:
    chat = db.get(models.Chat, cid)
    return chat.live_assistant, chat.active_assistant_message_id


def _text(message):
  return message.get("content") or "".join(
    block.get("content", "") for block in message.get("blocks") or []
  )


def _transcript(cid):
  return [(message.get("role"), _text(message)) for message in _load(cid)["messages"]]


def _reloaded(client, auth, cid):
  """The transcript as a reload reads it, with display ts strictly rising."""
  response = client.get(f"/api/chats/{cid}", headers=auth)
  assert response.status_code == 200, response.text
  messages = response.json()["messages"]
  stamps = [message["ts"] for message in messages]
  assert stamps == sorted(set(stamps)), stamps
  return [(message["role"], _text(message)) for message in messages]


def _owner_map(cid):
  from app.chat_writer import get_writer

  _drain_actor()
  return get_writer()._run_token_owner.get(cid)


def _admit_helper_results(token):
  delivery = {"results": [{"delegation_id": "helper-1", "result_id": "r-1"}]}
  with SessionLocal() as db:
    run = db.get(models.ChatRun, token)
    run.provider_execution_admitted = True
    run.activity_delivery_json = delivery
    db.commit()
  return delivery


def _stopped_run_with_its_reply_row(cid, token):
  """Run A: started, its reply saved, then stopped."""
  from app.chat_writer import Finalize, FinishRun

  _seed_chat(cid)
  _start(cid, token, "first", 1)
  _submit(Finalize(chat_id=cid, run_token=token, snapshot=_reply(token, "old reply")))
  _submit(FinishRun(chat_id=cid, run_token=token, terminal_status="stopped"))


def test_a_save_from_a_superseded_run_leaves_the_running_successor_alone(
  client, auth,
):
  """A newer run owns the chat when the old run's first save arrives. The old
  reply is written after its own owner message, before the newer one; the
  newer run's question, live reply, identity and admitted helper results are
  untouched, and its own reply still lands last."""
  from app.chat_writer import Finalize

  cid, old, new = "late-save-running", "rt-running-old", "rt-running-new"
  _seed_chat(cid)
  _start(cid, old, "first")
  _start(cid, new, "second")
  delivery = _admit_helper_results(new)
  with SessionLocal() as db:
    db.get(models.Chat, cid).pending_question_id = "question-of-new-turn"
    db.commit()
  before = _surface(cid)
  assert before[1] == new

  _submit(Finalize(
    chat_id=cid, run_token=old,
    snapshot=_reply(old, "old reply", {
      "type": "question", "question_id": "question-of-old-turn",
      "questions": [{"id": "q", "question": "Proceed?", "options": ["Yes"]}],
    }),
    incorporate_activity_delivery=True,
  ))

  with SessionLocal() as db:
    chat = db.get(models.Chat, cid)
    run = db.get(models.ChatRun, new)
    assert chat.pending_question_id == "question-of-new-turn"
    assert run.status == "running"
    assert run.activity_delivery_json == delivery
  assert _surface(cid) == before
  assert _reloaded(client, auth, cid) == [
    ("user", "first"), ("assistant", "old reply"), ("user", "second"),
  ]
  live_ts = before[0]["ts"]
  assert all(m["ts"] < live_ts for m in _load(cid)["messages"])

  _submit(Finalize(chat_id=cid, run_token=new, snapshot=_reply(new, "new reply")))

  assert _reloaded(client, auth, cid) == [
    ("user", "first"), ("assistant", "old reply"),
    ("user", "second"), ("assistant", "new reply"),
  ]
  assert _surface(cid) == (None, new)


def test_a_first_late_save_goes_before_a_finished_successors_turn(client, auth):
  """Run A is stopped before saving anything. Run B answers and finishes.
  A's reply, saved only now, sits after A's message and before B's, and B
  keeps the chat's assistant identity."""
  from app.chat_writer import Finalize, FinishRun

  cid, old, new = "late-first-save", "rt-first-old", "rt-first-new"
  _seed_chat(cid)
  _start(cid, old, "first")
  _submit(FinishRun(chat_id=cid, run_token=old, terminal_status="stopped"))
  _start(cid, new, "second")
  _submit(Finalize(chat_id=cid, run_token=new, snapshot=_reply(new, "new reply")))
  _submit(FinishRun(chat_id=cid, run_token=new, terminal_status="completed"))
  before = _surface(cid)

  _submit(Finalize(chat_id=cid, run_token=old, snapshot=_reply(old, "old reply")))

  assert _reloaded(client, auth, cid) == [
    ("user", "first"), ("assistant", "old reply"),
    ("user", "second"), ("assistant", "new reply"),
  ]
  assert _surface(cid) == before == (None, new)
  assert [m.get("id") for m in _load(cid)["messages"]
          if m.get("role") == "assistant"] == [old, new]


def test_a_save_from_the_owning_run_still_claims_the_surface():
  """The fence is exact: the run that owns the chat finalizes as before."""
  from app.chat_writer import Finalize

  cid, token = "late-save-owning", "rt-owning"
  _seed_chat(cid)
  _start(cid, token, "first", 1)

  _submit(Finalize(chat_id=cid, run_token=token, snapshot=_reply(token, "reply")))

  assert _surface(cid) == (None, token)
  assert _transcript(cid) == [("user", "first"), ("assistant", "reply")]


def test_a_late_save_leaves_a_finished_successors_question_and_identity_alone():
  """Run A is stopped with its reply saved. Run B then asks a continuation
  question, saves its reply and finishes parked on it, so no run is in flight
  and the writer's owner map is empty. A's late save may refresh A's row; it
  must not close B's question, take B's identity or touch B's helper results,
  because the chat's latest run is B."""
  from app.chat_writer import Finalize, FinishRun, QuestionCommit
  from app.decision_cards import saved_decision
  from app.questions import open_continuation_question

  cid, old, new = "late-save-finished", "rt-finished-old", "rt-finished-new"
  _stopped_run_with_its_reply_row(cid, old)
  _start(cid, new, "second", 5)
  delivery = _admit_helper_results(new)
  asking = _reply(new, "asking", {
    "type": "question", "question_id": "question-of-successor",
    "response_mode": "continuation",
    "questions": [{"id": "q", "question": "Proceed?", "options": ["Yes", "No"]}],
  })
  _submit(QuestionCommit(chat_id=cid, run_token=new, snapshot=asking))
  _submit(Finalize(chat_id=cid, run_token=new, snapshot=asking))
  _submit(FinishRun(
    chat_id=cid, run_token=new, terminal_status="interrupted",
    end_reason="owner_input",
  ))

  def state():
    with SessionLocal() as db:
      chat = db.get(models.Chat, cid)
      run = db.get(models.ChatRun, new)
      decision = saved_decision(db, cid, "question-of-successor")
      return {
        "pending_question_id": chat.pending_question_id,
        "active_assistant_message_id": chat.active_assistant_message_id,
        "live_assistant": chat.live_assistant,
        "decision_outcome": decision.outcome_json if decision is not None else None,
        "run_status": run.status,
        "helper_delivery": run.activity_delivery_json,
      }

  assert _owner_map(cid) is None
  before = state()
  assert before["pending_question_id"] == "question-of-successor"
  assert before["active_assistant_message_id"] == new
  assert before["helper_delivery"] == delivery

  _submit(Finalize(
    chat_id=cid, run_token=old, snapshot=_reply(old, "old reply and its tail"),
  ))

  assert _transcript(cid) == [
    ("user", "first"), ("assistant", "old reply and its tail"),
    ("user", "second"), ("assistant", "asking"),
  ]
  assert state() == before
  with SessionLocal() as db:
    chat = db.get(models.Chat, cid)
    assert open_continuation_question(chat, "question-of-successor") is not None


def test_a_closed_run_that_is_still_the_latest_finalizes_as_before():
  """A run already closed with no newer run started: the owner map is empty
  here too, and its save still claims the surface."""
  from app.chat_writer import Finalize, FinishRun

  cid, token = "late-save-still-latest", "rt-still-latest"
  _seed_chat(cid)
  _start(cid, token, "first", 1)
  _submit(FinishRun(chat_id=cid, run_token=token, terminal_status="stopped"))
  assert _owner_map(cid) is None

  _submit(Finalize(chat_id=cid, run_token=token, snapshot=_reply(token, "reply")))

  assert _transcript(cid) == [("user", "first"), ("assistant", "reply")]
  assert _surface(cid) == (None, token)


def test_a_late_save_is_fenced_by_the_durable_run_not_the_owner_map():
  """The owner map is process memory. With it empty while a newer run is the
  chat's latest and still running, an old run's save must still leave that
  run's live reply and identity alone. The map is cleared directly here; no
  production path is claimed to produce this exact state."""
  from app.chat_writer import Finalize, get_writer

  cid, old, new = "late-save-empty-map", "rt-map-old", "rt-map-new"
  _stopped_run_with_its_reply_row(cid, old)
  _start(cid, new, "second", 5)
  _drain_actor()
  get_writer()._run_token_owner.pop(cid, None)
  before = _surface(cid)
  assert (before[0] or {}).get("id") == new and before[1] == new

  _submit(Finalize(
    chat_id=cid, run_token=old, snapshot=_reply(old, "old reply and its tail"),
  ))

  assert _transcript(cid) == [
    ("user", "first"), ("assistant", "old reply and its tail"), ("user", "second"),
  ]
  assert _surface(cid) == before
  with SessionLocal() as db:
    assert db.get(models.ChatRun, new).status == "running"
