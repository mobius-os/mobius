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
  A's reply, saved only now, sits after A's message and before B's, and the
  chat's live reply and assistant identity stay as B left them."""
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
  assert _surface(cid) == before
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


# The position comes from the owner rows that started the run, never from
# comparing its start time with display ts. Sends stamped ahead of the server
# clock make the reserved reply ts follow the rows exactly, with no free ms.
def _future_ms():
  return int(time.time() * 1000) + 600_000


def _stamps(cid):
  return {m.get("id") or m.get("cid"): m.get("ts") for m in _load(cid)["messages"]}


def test_a_late_first_save_with_no_free_ms_keeps_the_successors_reply_ts(
  client, auth,
):
  """No ms is free between the two owner messages, and the running newer run
  reserved the next one for its reply. The old reply appends past that
  reservation instead of taking it. When the newer run saves, its reply keeps
  the reserved ts and goes before the old reply, so after both saves and a
  reload the stored order still rises with ts."""
  from app.chat_writer import Finalize

  cid, old, new = "late-save-no-room", "rt-room-old", "rt-room-new"
  first = _future_ms()
  _seed_chat(cid)
  _start(cid, old, "first", first)
  _start(cid, new, "second", first + 1)
  before = _surface(cid)
  reserved = before[0]["ts"]
  assert reserved == first + 2

  _submit(Finalize(chat_id=cid, run_token=old, snapshot=_reply(old, "old reply")))

  assert _surface(cid) == before
  assert _stamps(cid)[old] == reserved + 1
  assert _reloaded(client, auth, cid) == [
    ("user", "first"), ("user", "second"), ("assistant", "old reply"),
  ]

  _submit(Finalize(chat_id=cid, run_token=new, snapshot=_reply(new, "new reply")))

  assert _surface(cid) == (None, new)
  assert _stamps(cid)[new] == reserved
  assert _reloaded(client, auth, cid) == [
    ("user", "first"), ("user", "second"),
    ("assistant", "new reply"), ("assistant", "old reply"),
  ]


def test_a_late_first_save_follows_its_message_when_start_bumped_its_ts(
  client, auth,
):
  """An earlier row is stamped ahead of the server clock, so StartTurn bumps
  the old run's message past it: every row is now stamped after the old run
  began. The reply still goes right after its own message, before the newer
  turn, and both runs' replies survive finalization and a reload in order."""
  from app.chat_writer import Finalize, FinishRun

  cid, early, old, new = "late-save-bumped", "rt-bump-early", "rt-bump-old", "rt-bump-new"
  ahead = _future_ms()
  _seed_chat(cid)
  _start(cid, early, "zero", ahead)
  _submit(FinishRun(chat_id=cid, run_token=early, terminal_status="stopped"))
  _start(cid, old, "first", 1)
  assert _stamps(cid)[f"{old}-cid"] == ahead + 1
  _start(cid, new, "second", ahead + 1000)
  before = _surface(cid)

  _submit(Finalize(chat_id=cid, run_token=old, snapshot=_reply(old, "old reply")))

  assert _surface(cid) == before
  assert _stamps(cid)[old] == ahead + 2
  assert _reloaded(client, auth, cid) == [
    ("user", "zero"), ("user", "first"), ("assistant", "old reply"),
    ("user", "second"),
  ]

  _submit(Finalize(chat_id=cid, run_token=new, snapshot=_reply(new, "new reply")))

  assert _surface(cid) == (None, new)
  assert _stamps(cid)[new] == before[0]["ts"]
  assert _reloaded(client, auth, cid) == [
    ("user", "zero"), ("user", "first"), ("assistant", "old reply"),
    ("user", "second"), ("assistant", "new reply"),
  ]


def test_a_late_first_save_appends_when_a_later_row_breaks_the_ts_order(
  client, auth,
):
  """A row after the newer message is stamped before the old run's message.
  No ts can sit after that message and below every later row, so the reply
  appends instead of renumbering anything."""
  from app import transcript_rows
  from app.chat_writer import Finalize

  cid, old, new = "late-save-unordered", "rt-order-old", "rt-order-new"
  first = _future_ms()
  _seed_chat(cid)
  _start(cid, old, "first", first)
  _start(cid, new, "second", first + 100)
  _drain_actor()
  with SessionLocal() as db:
    transcript_rows.append(db, db.get(models.Chat, cid), {
      "role": "user", "content": "queued", "cid": "queued-cid", "ts": first - 5,
    })
    db.commit()
  before = _surface(cid)

  _submit(Finalize(chat_id=cid, run_token=old, snapshot=_reply(old, "old reply")))

  assert _surface(cid) == before
  assert [text for _role, text in _transcript(cid)] == [
    "first", "second", "queued", "old reply",
  ]
  assert _stamps(cid)[old] > before[0]["ts"]


def test_a_late_post_steer_reply_follows_the_steered_owner_row(client, auth):
  """The cut records Q2 as this run's latest origin. A late A2 must not
  jump back before A1 and Q2 just because Q1 started the run."""
  import asyncio
  from app.chat import create_broadcast
  from app.chat_event_sink import ChatEventSink
  from app.chat_writer import Finalize

  cid, old, new = "late-save-steered", "rt-steered-old", "rt-steered-new"
  first = _future_ms()
  _seed_chat(cid)
  _start(cid, old, "first", first)
  sink = ChatEventSink(create_broadcast(cid), cid, run_token=old)
  sink.publish({"type": "text", "content": "before steer"})
  asyncio.run(sink.split_for_steer(
    {"role": "user", "content": "steer", "cid": "steer-cid", "ts": first + 10},
    [],
  ))
  segment_id = sink.assistant_message_id
  assert segment_id == f"{old}:assistant:1"
  _start(cid, new, "second", first + 100)
  before = _surface(cid)

  _submit(Finalize(chat_id=cid, run_token=old, snapshot=_reply(segment_id, "after steer")))
  assert _surface(cid) == before
  assert _reloaded(client, auth, cid) == [
    ("user", "first"), ("assistant", "before steer"),
    ("user", "steer"), ("assistant", "after steer"), ("user", "second"),
  ]
  _submit(Finalize(chat_id=cid, run_token=new, snapshot=_reply(new, "new reply")))
  assert _reloaded(client, auth, cid) == [
    ("user", "first"), ("assistant", "before steer"),
    ("user", "steer"), ("assistant", "after steer"),
    ("user", "second"), ("assistant", "new reply"),
  ]


def test_repeated_steers_anchor_each_late_reply_to_its_exact_segment(client, auth):
  """The sink sends empty ownership tokens at each cut. Two segment IDs
  still retain separate durable Q2/Q3 origins after a successor starts."""
  import asyncio
  from app.chat import create_broadcast
  from app.chat_event_sink import ChatEventSink
  from app.chat_writer import Finalize

  cid, old, new = "late-save-two-steers", "rt-two-steers-old", "rt-two-steers-new"
  first = _future_ms()
  _seed_chat(cid)
  _start(cid, old, "first", first)
  sink = ChatEventSink(create_broadcast(cid), cid, run_token=old)
  asyncio.run(sink.split_for_steer(
    {"role": "user", "content": "first steer", "cid": "steer-one", "ts": first + 10}, [],
  ))
  first_segment = sink.assistant_message_id
  asyncio.run(sink.split_for_steer(
    {"role": "user", "content": "second steer", "cid": "steer-two", "ts": first + 30}, [],
  ))
  second_segment = sink.assistant_message_id
  assert (first_segment, second_segment) == (
    f"{old}:assistant:1", f"{old}:assistant:2",
  )
  _start(cid, new, "successor", first + 100)

  _submit(Finalize(chat_id=cid, run_token=old,
                   snapshot=_reply(first_segment, "first continuation")))
  _submit(Finalize(chat_id=cid, run_token=old,
                   snapshot=_reply(second_segment, "second continuation")))
  assert _reloaded(client, auth, cid) == [
    ("user", "first"), ("user", "first steer"),
    ("assistant", "first continuation"), ("user", "second steer"),
    ("assistant", "second continuation"), ("user", "successor"),
  ]
  _submit(Finalize(chat_id=cid, run_token=new, snapshot=_reply(new, "new reply")))
  assert _reloaded(client, auth, cid)[-2:] == [
    ("user", "successor"), ("assistant", "new reply"),
  ]

def _compact(cid, summary):
  """Append a manual compaction briefing (an id-less assistant row)."""
  from app import transcript_rows
  from app.chat_writer import PersistCompaction, messages_fingerprint

  _drain_actor()
  with SessionLocal() as db:
    chat = db.get(models.Chat, cid)
    provider = chat.provider or "claude"
    source = messages_fingerprint(transcript_rows.read_all(db, chat))
  result = _submit(PersistCompaction(
    chat_id=cid, run_token="rt-compaction", summary=summary,
    expected_provider=provider, source_messages_hash=source,
  ))
  assert result["status"] == "committed", result


def test_a_late_first_save_after_a_compaction_leaves_the_briefing_alone(
  client, auth,
):
  """Run A is stopped before saving. Run B answers and finishes, then the
  owner compacts, appending an id-less briefing as the last row. A's first
  save, arriving only now, must not adopt and overwrite that briefing: it is
  written as A's own row after A's message, and the briefing stays last."""
  from app.chat_writer import Finalize, FinishRun

  cid, old, new = "late-save-compacted", "rt-compact-old", "rt-compact-new"
  _seed_chat(cid)
  _start(cid, old, "first")
  _submit(FinishRun(chat_id=cid, run_token=old, terminal_status="stopped"))
  _start(cid, new, "second")
  _submit(Finalize(chat_id=cid, run_token=new, snapshot=_reply(new, "new reply")))
  _submit(FinishRun(chat_id=cid, run_token=new, terminal_status="completed"))
  _compact(cid, "the briefing")
  briefing = _load(cid)["messages"][-1]
  assert briefing.get("kind") == "compaction" and briefing.get("id") is None
  before = _surface(cid)

  _submit(Finalize(chat_id=cid, run_token=old, snapshot=_reply(old, "old reply")))

  assert _reloaded(client, auth, cid) == [
    ("user", "first"), ("assistant", "old reply"),
    ("user", "second"), ("assistant", "new reply"),
    ("assistant", "the briefing"),
  ]
  assert _load(cid)["messages"][-1] == briefing
  assert _surface(cid) == before


def test_a_late_save_with_no_origin_appends_after_a_compaction_briefing(
  client, auth,
):
  """With A's origin forgotten (the writer keeps a bounded in-process record),
  A's late first save has nowhere to anchor. It appends as its own row after
  the briefing instead of overwriting it."""
  from app.chat_writer import Finalize, FinishRun

  cid, old, new = "late-save-compacted-unanchored", "rt-unanch-old", "rt-unanch-new"
  _seed_chat(cid)
  _start(cid, old, "first")
  _submit(FinishRun(chat_id=cid, run_token=old, terminal_status="stopped"))
  _start(cid, new, "second")
  _submit(Finalize(chat_id=cid, run_token=new, snapshot=_reply(new, "new reply")))
  _submit(FinishRun(chat_id=cid, run_token=new, terminal_status="completed"))
  _drain_actor()
  from app.chat_writer import get_writer
  get_writer()._reply_origins.clear()
  _compact(cid, "the briefing")
  briefing = _load(cid)["messages"][-1]
  before = _surface(cid)

  _submit(Finalize(chat_id=cid, run_token=old, snapshot=_reply(old, "old reply")))

  assert [text for _role, text in _transcript(cid)] == [
    "first", "second", "new reply", "the briefing", "old reply",
  ]
  assert _load(cid)["messages"][-2] == briefing
  assert _surface(cid) == before
  assert _reloaded(client, auth, cid)[-1] == ("assistant", "old reply")


def test_a_late_save_rewrites_its_own_row_after_a_compaction():
  """A saved its reply before it was stopped. After B and a compaction, A's
  late save finds its own row by id and refreshes it in place; the briefing
  and B's reply keep their content and position."""
  from app.chat_writer import Finalize, FinishRun

  cid, old, new = "late-save-own-row-compacted", "rt-own-old", "rt-own-new"
  _stopped_run_with_its_reply_row(cid, old)
  _start(cid, new, "second", 5)
  _submit(Finalize(chat_id=cid, run_token=new, snapshot=_reply(new, "new reply")))
  _submit(FinishRun(chat_id=cid, run_token=new, terminal_status="completed"))
  _compact(cid, "the briefing")
  briefing = _load(cid)["messages"][-1]
  before = _surface(cid)

  _submit(Finalize(
    chat_id=cid, run_token=old, snapshot=_reply(old, "old reply and its tail"),
  ))

  assert _transcript(cid) == [
    ("user", "first"), ("assistant", "old reply and its tail"),
    ("user", "second"), ("assistant", "new reply"),
    ("assistant", "the briefing"),
  ]
  assert _load(cid)["messages"][-1] == briefing
  assert _surface(cid) == before


def test_the_owning_run_still_adopts_a_trailing_id_less_reply():
  """Legacy rows: an id-less trailing assistant reply is still the reply the
  owning run's save refreshes, so the exact-id rule is for superseded saves
  only."""
  from app import transcript_rows
  from app.chat_writer import Finalize

  cid, token = "owning-adopts-legacy", "rt-owning-legacy"
  _seed_chat(cid)
  _start(cid, token, "first", 1)
  _drain_actor()
  with SessionLocal() as db:
    transcript_rows.append(db, db.get(models.Chat, cid), {
      "role": "assistant", "content": "legacy partial", "ts": 2,
    })
    db.commit()

  _submit(Finalize(chat_id=cid, run_token=token, snapshot=_reply(token, "reply")))

  assert _transcript(cid) == [("user", "first"), ("assistant", "reply")]
  assert _surface(cid) == (None, token)


def test_reply_origins_stay_out_of_the_stored_and_served_rows(client, auth):
  """The writer remembers where each reply segment began without writing
  that into the transcript: neither a stored row nor the chat a reload reads
  carries any private key from a run start, a steer or a late save."""
  import asyncio
  from app.chat import create_broadcast
  from app.chat_event_sink import ChatEventSink
  from app.chat_writer import Finalize

  cid, old, new = "late-save-private", "rt-private-old", "rt-private-new"
  first = _future_ms()
  _seed_chat(cid)
  _start(cid, old, "first", first)
  sink = ChatEventSink(create_broadcast(cid), cid, run_token=old)
  asyncio.run(sink.split_for_steer(
    {"role": "user", "content": "steer", "cid": "steer-private", "ts": first + 10},
    [],
  ))
  segment_id = sink.assistant_message_id
  _start(cid, new, "second", first + 100)
  _submit(Finalize(chat_id=cid, run_token=old, snapshot=_reply(old, "old reply")))
  _submit(Finalize(chat_id=cid, run_token=old,
                   snapshot=_reply(segment_id, "after steer")))

  assert _reloaded(client, auth, cid) == [
    ("user", "first"), ("assistant", "old reply"), ("user", "steer"),
    ("assistant", "after steer"), ("user", "second"),
  ]
  served = client.get(f"/api/chats/{cid}", headers=auth).json()["messages"]
  for rows in (_load(cid)["messages"], served):
    assert [sorted(k for k in row if k.startswith("_")) for row in rows] == [
      [] for _ in rows
    ]


def test_live_saves_from_a_superseded_run_leave_the_newer_run_alone():
  """Every run-tied live save, not only Finalize, obeys the same rule: a
  barrier, a stream snapshot or an error state from the old run arriving
  after a newer run started must not replace the newer run's live reply or
  take its assistant identity."""
  from app.chat_writer import (
    PersistError, PersistTranscript, PersistTranscriptBarrier, get_writer,
  )

  cid, old, new = "late-live-save", "rt-live-old", "rt-live-new"
  _seed_chat(cid)
  _start(cid, old, "first")
  _start(cid, new, "second")
  before = _surface(cid)
  assert (before[0] or {}).get("id") == new and before[1] == new

  assert _submit(PersistTranscriptBarrier(
    chat_id=cid, run_token=old, snapshot=_reply(old, "old barrier"),
  )) is True
  assert _surface(cid) == before
  get_writer().submit(PersistTranscript(
    chat_id=cid, run_token=old, snapshot=_reply(old, "old stream"),
  ))
  _submit(PersistError(
    chat_id=cid, run_token=old, snapshot=_reply(old, "old error"),
  ))
  _drain_actor()
  assert _surface(cid) == before
  assert _transcript(cid) == [("user", "first"), ("user", "second")]

  assert _submit(PersistTranscriptBarrier(
    chat_id=cid, run_token=new, snapshot=_reply(new, "new barrier"),
  )) is True
  live, owner = _surface(cid)
  assert (live["id"], _text(live), owner) == (new, "new barrier", new)
