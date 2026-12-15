"""The server's own event order at the owner-question moments.

The frontend's mounted question-block fixtures replay this order
(frontend/src/components/ChatView/__tests__/ownerServerTrace.json), so they
run against what the server really sends rather than an order guessed per
test. Each recorded step is one event on the chat's stream or the shell's
system stream, with the data a read would return at that moment: whether the
reply is saved, whether its run has ended, the block site and the projection
version.

Re-record after changing a turn end, an answer or the owner projection:
  MOBIUS_RECORD_OWNER_TRACE=1 PYTHONDONTWRITEBYTECODE=1 \
    scripts/wt-pytest.sh backend/tests/test_owner_turn_trace.py
then run the owner mounted suites (ownerBlock*.test.js) against it.
"""
import asyncio
import json
import os
from pathlib import Path

import pytest

from app import chat as chat_mod, models
from app.broadcast import ChatBroadcast, get_system_broadcast
from app.database import SessionLocal
from app.run_end_times import run_ended_ts
from app.transcript_rows import history
from tests import owner_input_fixtures as inputs
from tests.owner_input_fixtures import boot, isolated_restart_source, no_wake  # noqa: F401

TRACE = (Path(__file__).resolve().parents[2] / "frontend" / "src" / "components" / "ChatView"
         / "__tests__" / "ownerServerTrace.json")
# What the fixtures replay; transport noise (deltas, usage, heartbeats) is not.
KEPT = {"owner_requests_changed", "done", "text_final", "chat_run_finished", "chat_run_started",
        "chat_wait_changed", "chat_owner_input_changed"}


def _state(chat_id: str, run_id: str | None) -> dict:
  """What a detail read would return at this instant."""
  with SessionLocal() as session:
    chat = session.get(models.Chat, chat_id)
    rows = list(history(chat))
    saved = any(row.get("role") == "assistant" and row.get("id") == run_id for row in rows)
    ended = run_id is not None and run_ended_ts(session, chat_id, {run_id}).get(run_id) is not None
    return {
      "reply_saved": saved,
      "reply_ended": ended,
      "block_site": chat.owner_block_run_id,
      "version": chat.owner_requests_version,
    }


@pytest.fixture
def recorder(monkeypatch):
  steps: list[dict] = []
  context = {"chat_id": None, "run_id": None}

  def record(channel, event):
    kind = event.get("type")
    if kind not in KEPT or context["chat_id"] is None:
      return
    step = {"channel": channel, "type": kind}
    if kind == "owner_requests_changed":
      step["requests"] = len(event.get("requests") or [])
      step["block_run_id"] = "this run" if event.get("block_run_id") == context["run_id"] else "earlier run"
    if kind == "done":
      step["run_ended_ts"] = event.get("run_ended_ts") is not None
    if kind == "chat_wait_changed":
      step["source"] = event.get("source")
    step["at"] = _state(context["chat_id"], context["run_id"])
    step["at"]["block_site"] = ("this run" if step["at"]["block_site"] == context["run_id"]
                                else "earlier run")
    steps.append(step)

  chat_publish = ChatBroadcast.publish
  # Record on the singleton every system event goes through, not on the
  # class: an earlier test in the same worker that monkeypatched the
  # singleton's own `publish` leaves a bound method on the instance when it
  # is undone, and that instance attribute hides any class-level patch, so
  # the whole system channel would silently go unrecorded.
  system = get_system_broadcast()
  system_publish = system.publish

  def on_chat(self, event):
    record("chat", event)
    return chat_publish(self, event)

  def on_system(event):
    record("system", event)
    return system_publish(event)

  monkeypatch.setattr(ChatBroadcast, "publish", on_chat)
  monkeypatch.setattr(system, "publish", on_system)
  return steps, context


async def _complete(chat_id, run_id, monkeypatch, text="The notes are ready."):
  """End the running turn through the real terminal path, run-finished signal included."""
  from app.broadcast import create_broadcast, remove_broadcast
  from app.chat_event_sink import ChatEventSink

  monkeypatch.setattr(chat_mod, "_schedule_continuation", lambda **kwargs: None)
  broadcast = create_broadcast(chat_id)
  sink = ChatEventSink(broadcast, chat_id, run_token=run_id)
  sink.publish({"type": "text", "content": text})
  try:
    await chat_mod._complete_turn(bc=broadcast, sink=sink, db=SessionLocal(), chat_id=chat_id,
                                  run_gen=None, provider_id="codex", cost_usd=0, close_browser=False)
    # The turn-end notifications (run-finished, wait and owner-input changes)
    # are published by in-turn side tasks, so wait for them before the caller
    # snapshots the recorded order. Otherwise a busy event loop — most reliably
    # a parallel CI shard — lets the snapshot run first and drops them, exactly
    # as the shared complete_turn helper's `side_tasks` option guards against.
    await asyncio.gather(*list(sink._side_tasks))
  finally:
    remove_broadcast(chat_id)


@pytest.mark.asyncio
async def test_the_server_order_at_the_owner_question_moments(
  client, auth, chat, db, monkeypatch, recorder, no_wake,
):
  """Each moment's events, in the order the server publishes them."""
  steps, context = recorder
  trace = {}

  # A turn end with nothing open: no owner event at all.
  quiet = f"quiet-{chat.id}"
  inputs.start_run(db, chat.id, quiet, "Draft the notes.")
  context.update(chat_id=chat.id, run_id=quiet)
  await _complete(chat.id, quiet, monkeypatch)
  trace["turn_end_nothing_open"] = list(steps)

  asking = f"ask-{chat.id}"
  headers = inputs.start_run(db, chat.id, asking, "Get the notes ready; ask me what you need.")
  for key, prompt in (("publish", "Publish the notes?"), ("tone", "How formal?")):
    assert inputs.edit(client, chat.id, headers, op="add", key=key, prompt=prompt).status_code == 200

  # A turn that asked ends: the show step, then the run's close moves the site.
  steps.clear()
  context["run_id"] = asking
  await _complete(chat.id, asking, monkeypatch)
  trace["turn_end_shows_new"] = list(steps)

  # The owner answers one of two: the answer's commit, then its 202.
  steps.clear()
  context["run_id"] = None
  response = inputs.answer(client, auth, chat.id, inputs.item("publish", text="Yes"))
  assert response.status_code == 202, response.text
  trace["answer_commit"] = [*steps, {"channel": "http", "type": "answers_response",
                                     "requests": len(response.json()["requests"])}]

  # A later turn ends with a question still open and nothing new: only the
  # site move.
  later = f"later-{chat.id}"
  assert inputs.start_turn(chat.id, later, "Publish it.")
  steps.clear()
  context["run_id"] = later
  await _complete(chat.id, later, monkeypatch, "Published.")
  trace["turn_end_keeps_open"] = list(steps)

  recorded = json.dumps(trace, indent=2) + "\n"
  if os.environ.get("MOBIUS_RECORD_OWNER_TRACE") == "1":
    TRACE.write_text(recorded)
  assert TRACE.exists(), "record the trace: MOBIUS_RECORD_OWNER_TRACE=1 (see this module's docstring)"
  # The chat stream and the system stream are separate connections: only the
  # order within each is the server's to keep (a stream event published off
  # the event loop is handed to the loop that owns the chat's stream).
  assert _by_channel(json.loads(TRACE.read_text())) == _by_channel(trace), (
    "the server's order changed: re-record the trace (this module's docstring) and run the owner mounted suites")


def _by_channel(trace: dict) -> dict:
  return {moment: {channel: [step for step in steps if step["channel"] == channel]
                   for channel in sorted({step["channel"] for step in steps})}
          for moment, steps in trace.items()}
