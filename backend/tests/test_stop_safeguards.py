"""An owner's Stop keeps its meaning when the restart drain or the writer
boundary gets in its way.

- A Stop pressed while a planned restart drain is still interrupting the turn
  must end that turn as stopped. Without the takeover the drain parks the run
  with its restart nonce, and the work the owner stopped resumes by itself
  after the restart.
- A Stop whose writer boundary (`PrepareChatStop`) fails must still interrupt
  the provider and report itself as not stopped, so the caller retries.
  Without that, the failure escaped after the generation bump and before any
  handle was stopped: the request errored and the turn kept running.
"""

import asyncio

from app import chat as chat_mod
from app import chat_writer
from app.runner_registry import registry

from tests.test_drain_for_restart import _chat, _drain_writer, _live_turn, _run
from tests.test_storage_pause import _gated_live_turn, _stop


def test_owner_stop_during_a_restart_drain_ends_the_run_instead_of_parking_it():
  cid = "drain-vs-owner-stop"
  handle = _gated_live_turn(cid)
  drained_generation = chat_mod.current_run_generation(cid)

  async def scenario():
    drain = asyncio.create_task(
      chat_mod.drain_all_for_restart(restart_nonce="restart-nonce-stop"),
    )
    await handle.stopping.wait()
    stop = asyncio.create_task(_stop(cid))
    await asyncio.sleep(0.05)
    handle.gate.set()
    return await drain, await stop

  try:
    _, outcome = asyncio.run(scenario())
    _drain_writer()
  finally:
    chat_mod.draining = False
    registry._admission_closed = False

  assert outcome.stopped is True
  assert outcome.receipt is not None
  run = _run(cid)
  assert run["status"] == "stopped"
  assert cid not in chat_mod._park_handoffs
  # The turn's own terminal transition still finds Stop's record for its
  # generation, so it saves its reply as stopped rather than bowing out.
  assert chat_mod._clear_after_terminal_generation[cid] == drained_generation
  assert chat_mod._clear_after_terminal_status[cid] == "stopped"
  assert chat_mod.current_run_generation(cid) == drained_generation + 1
  # The drain's snapshot kept the partial reply.
  blocks = _chat(cid)["messages"][-1]["blocks"]
  assert any(b.get("content") == "partial answer" for b in blocks)


def test_a_stop_whose_writer_boundary_fails_still_interrupts_and_asks_for_a_retry(
  monkeypatch,
):
  cid = "stop-boundary-fails"
  _, _, handle = _live_turn(cid, pending=[
    {"role": "user", "content": "queued", "ts": 2,
     "_owner_input_at": "2026-12-14T10:00:00+00:00"},
  ])
  real_prepare = chat_writer.ChatWriterActor._prepare_chat_stop

  def failing_prepare(self, db, cmd):
    raise chat_writer._PersistFailed("PrepareChatStop did not persist")

  monkeypatch.setattr(chat_writer.ChatWriterActor, "_prepare_chat_stop", failing_prepare)
  outcome = asyncio.run(_stop(cid))
  _drain_writer()

  assert outcome.stopped is False
  assert outcome.receipt is None
  assert handle.stop_calls == 1
  assert registry.get_handles(cid) == []
  assert _chat(cid)["pending"][0]["held"] is True

  # The retry reaches the boundary and certifies the stop.
  monkeypatch.setattr(chat_writer.ChatWriterActor, "_prepare_chat_stop", real_prepare)
  retry = asyncio.run(_stop(cid))
  _drain_writer()

  assert retry.stopped is True
  assert retry.receipt == {"chat_id": cid, "run_id": f"rt-{cid}"}
