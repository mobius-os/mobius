"""After a Stop, nothing below the stopped chat starts again by itself.

A chat's Stop cancels its direct helpers that are still working, each with
everything below it, as it always has. A helper that had already finished its
turn keeps its result and its open question, and the work below it is not
cancelled. Every helper the Stop reaches, at any depth, records the exact
child run that was its latest at that moment. While that run is still the
helper's latest:

- nothing automatic may start the helper again (a late result from one of its
  own helpers, a queued row, a recovered answer), and
- the helper's own result does not wake its parent.

Only an explicit act lifts this: the parent's answer to the helper's question,
a follow-up, or the owner's own message. Each starts a newer run, so the
recorded run stops matching. Saved results and questions stay where they are
and reach the next explicit turn through its ordinary context.
"""

import asyncio
from datetime import timedelta

import pytest

import app.chat as chat_mod
from app import delegations, models, transcript_rows
from app.broadcast import remove_broadcast
from app.chat_queue import TerminalDisposition
from app.chat_writer import (
  StartActivityContinuation, StartContinuationBlocked, get_writer,
)
from app.timeutil import now_naive_utc
from tests.test_delegation_questions import (  # noqa: F401  (schedules is a fixture)
  PROMPT,
  _answer, _asked, _capture_activity_starts, _commit_answer_without_scheduling,
  _drain, _open_question_id, _queued_answers, _seed, _settle, _settled_helper, _status,
  _sweep_idle_queues, _waiting_at_gate, _wake_in_asking_root, schedules,
)


@pytest.fixture(autouse=True)
def _owner(owner_token):
  """Every bearer here is minted for the one owner account."""
  return owner_token


def _stop(parent_chat_id):
  """The owner's Stop on one chat, as it reaches the helpers below it."""
  return asyncio.run(delegations.stop_helpers_under(parent_chat_id))


def _boundary(db, row):
  db.expire_all()
  return db.get(models.Delegation, row.id).stop_boundary_run_id


def _clear_boundary(db, row):
  db.expire_all()
  db.get(models.Delegation, row.id).stop_boundary_run_id = None
  db.commit()


def _automatic_wakes(*child_chat_ids, parents=()):
  """Every automatic delivery path for these settled children, once each."""
  for child_chat_id in child_chat_ids:
    asyncio.run(delegations.wake_parent_after_child_settled(child_chat_id))
  for parent_chat_id in parents:
    asyncio.run(delegations.deliver_results_after_parent_settled(parent_chat_id))
  asyncio.run(delegations.wake_parents_for_completed_delegations())


def _owed_result_ids(db, parent_chat_id, source_work_id):
  db.expire_all()
  delivery = delegations.build_delegation_result_context(
    db, parent_chat_id, source_work_id=source_work_id,
  )
  return set(delivery.delegation_ids)


def _finished_child(db, suffix, parent, parent_root, text="Inventory done."):
  """A helper of ``parent`` whose result exists but has not reached it."""
  row = _seed(db, suffix, parent_id=parent.child_chat_id, parent_root=parent_root)
  _settle(db, row.child_chat_id, f"ask-{suffix}", text=text)
  return row


# --- What a Stop records -------------------------------------------------------


def test_stop_records_the_latest_run_of_every_helper_it_reaches(client, db, schedules):
  h1, _question_id = _settled_helper(client, db, "kept", "needs_input")
  working = _seed(db, "working", parent_id=h1.child_chat_id, parent_root="ask-kept")
  finished = _finished_child(db, "finished", h1, "ask-kept")
  elsewhere, _ = _settled_helper(client, db, "elsewhere", "completed")
  assert [_boundary(db, row) for row in (h1, working, finished, elsewhere)] == [None] * 4

  # Work below a settled helper is held, not cancelled.
  assert _stop(h1.parent_chat_id) == []

  assert _boundary(db, h1) == "ask-kept"
  assert _boundary(db, finished) == "ask-finished"
  assert _boundary(db, working) == "ask-working"
  assert _status(db, working) == "running"
  # Another chat's helpers are not part of this Stop.
  assert _boundary(db, elsewhere) is None
  assert _status(db, elsewhere) == "completed"


def test_a_repeated_stop_changes_nothing(client, db, schedules):
  h1, question_id = _settled_helper(client, db, "again", "needs_input")
  _finished_child(db, "again-child", h1, "ask-again")

  assert _stop(h1.parent_chat_id) == []
  first = _boundary(db, h1)
  assert _stop(h1.parent_chat_id) == []

  assert _boundary(db, h1) == first == "ask-again"
  assert _status(db, h1) == "needs_input"
  assert _open_question_id(db, h1) == question_id


# --- Late results --------------------------------------------------------------


def test_a_finished_grandchilds_result_does_not_wake_its_stopped_parent(
  client, db, schedules, monkeypatch,
):
  # Top -> H1 -> H3. H1 and H3 have both finished; H3's result is still owed
  # to H1 when the owner stops the top chat.
  h1, _ = _settled_helper(client, db, "quiet", "completed")
  h3 = _finished_child(db, "quiet-grandchild", h1, "ask-quiet")
  # The same shape under a chat nobody stopped.
  g1, _ = _settled_helper(client, db, "free", "completed")
  g3 = _finished_child(db, "free-grandchild", g1, "ask-free")
  starts = _capture_activity_starts(monkeypatch)

  assert _stop(h1.parent_chat_id) == []
  _automatic_wakes(
    h3.child_chat_id, g3.child_chat_id,
    parents=(h1.child_chat_id, g1.child_chat_id),
  )

  woken = {start["chat_id"] for start in starts}
  assert h1.child_chat_id not in woken
  assert g1.child_chat_id in woken
  # The result is neither dropped nor recorded as delivered: H1's next
  # explicit turn still receives it.
  db.expire_all()
  row = db.get(models.Delegation, h3.id)
  assert (row.delivered_run_id, row.incorporated_run_id) == (None, None)
  assert h3.id in _owed_result_ids(db, h1.child_chat_id, "ask-quiet")
  assert _status(db, h1) == "completed"


def test_a_helper_that_outlived_the_stop_does_not_wake_its_parent_when_it_finishes(
  client, db, schedules, monkeypatch,
):
  # The straggler runs below a settled helper, so the Stop holds it without
  # cancelling it, and it finishes on its own afterwards.
  h1, question_id = _settled_helper(client, db, "holder", "needs_input")
  straggler = _seed(db, "straggler", parent_id=h1.child_chat_id, parent_root="ask-holder")
  starts = _capture_activity_starts(monkeypatch)

  assert _stop(h1.parent_chat_id) == []

  assert _status(db, straggler) == "running"
  assert _boundary(db, straggler) == "ask-straggler"
  # The same run finishes on its own after the Stop.
  _settle(db, straggler.child_chat_id, "ask-straggler", text="Done anyway.")
  _automatic_wakes(straggler.child_chat_id, parents=(h1.child_chat_id,))

  assert starts == []
  assert straggler.id in _owed_result_ids(db, h1.child_chat_id, "ask-holder")
  assert _status(db, h1) == "needs_input"
  assert _open_question_id(db, h1) == question_id


def test_a_direct_helper_whose_stop_times_out_keeps_the_receipt_and_never_wakes(
  client, owner_token, db, schedules, monkeypatch,
):
  # Top -> H1, and H1 is still working. The owner's Stop cannot end H1's
  # provider within the bound; H1 finishes on its own a moment later.
  h1 = _seed(db, "late-settle")
  top = h1.parent_chat_id
  starts = _capture_activity_starts(monkeypatch)
  real_stop = chat_mod._stop_chat_for_locked

  async def h1_still_draining(chat_id, *args, **kwargs):
    if chat_id == h1.child_chat_id:
      return chat_mod.ChatStopOutcome(False)
    return await real_stop(chat_id, *args, **kwargs)

  with monkeypatch.context() as stuck:
    stuck.setattr(chat_mod, "_stop_chat_for_locked", h1_still_draining)
    stuck.setattr(chat_mod, "is_chat_running", lambda chat_id: chat_id == h1.child_chat_id)
    response = client.post(
      "/api/chat/stop", json={"chat_id": top}, headers={"Authorization": f"Bearer {owner_token}"},
    )

  assert response.status_code == 200, response.text
  body = response.json()
  # The receipt certifies only the top chat's own run, so it stands; H1 is not
  # listed because it was not cancelled.
  assert body["stopped"] is True
  assert body["stop_receipt"] == {"chat_id": top, "run_id": h1.parent_root_run_id}
  assert body["cancelled_delegations"] == []
  assert db.get(models.Delegation, h1.id).cancelled_at is None
  assert _boundary(db, h1) == "ask-late-settle"

  _settle(db, h1.child_chat_id, "ask-late-settle", text="Finished after the Stop.")
  _automatic_wakes(h1.child_chat_id, parents=(top,))

  assert starts == []
  assert h1.id in _owed_result_ids(db, top, h1.parent_root_run_id)


def test_the_route_cancels_and_lists_only_working_direct_helpers(
  client, owner_token, db, schedules,
):
  # Top -> W (working) -> W2 (working); top -> S (settled) -> S2 (working).
  w = _seed(db, "route-w")
  top = w.parent_chat_id
  w2 = _seed(db, "route-w2", parent_id=w.child_chat_id, parent_root="ask-route-w")
  s, _ = _settled_helper(
    client, db, "route-s", "completed", parent_id=top, parent_root=w.parent_root_run_id,
  )
  s2 = _seed(db, "route-s2", parent_id=s.child_chat_id, parent_root="ask-route-s")

  response = client.post(
    "/api/chat/stop", json={"chat_id": top}, headers={"Authorization": f"Bearer {owner_token}"},
  )

  assert response.status_code == 200, response.text
  body = response.json()
  assert body["stopped"] is True
  assert body["stop_receipt"] == {"chat_id": top, "run_id": w.parent_root_run_id}
  assert body["cancelled_delegations"] == [w.id]
  assert [_status(db, row) for row in (w, w2, s, s2)] == [
    "cancelled", "cancelled", "completed", "running",
  ]
  assert [_boundary(db, row) for row in (s, s2)] == ["ask-route-s", "ask-route-s2"]


def test_a_stop_that_did_not_stop_the_chat_reaches_no_helper(
  client, owner_token, db, schedules, monkeypatch,
):
  h1 = _seed(db, "unstopped")
  top = h1.parent_chat_id

  async def top_still_draining(chat_id, *args, **kwargs):
    assert chat_id == top
    return chat_mod.ChatStopOutcome(False)

  monkeypatch.setattr(chat_mod, "_stop_chat_for_locked", top_still_draining)
  response = client.post(
    "/api/chat/stop", json={"chat_id": top}, headers={"Authorization": f"Bearer {owner_token}"},
  )

  assert response.status_code == 200, response.text
  assert response.json() == {
    "stopped": False, "cleared_pending_cids": [],
    "cancelled_delegations": [], "stop_receipt": None,
  }
  assert _status(db, h1) == "running"
  assert _boundary(db, h1) is None


def test_a_helpers_result_does_not_wake_a_top_chat_that_was_stopped_while_idle(
  client, db, schedules, monkeypatch,
):
  # The top chat's own turn had ended, so its Stop left no stopped run behind.
  h1, _ = _settled_helper(client, db, "idle-top", "completed")
  parent_root = db.get(models.ChatRun, h1.parent_root_run_id)
  assert parent_root.status == "completed"
  starts = _capture_activity_starts(monkeypatch)

  assert _stop(h1.parent_chat_id) == []
  _automatic_wakes(h1.child_chat_id, parents=(h1.parent_chat_id,))

  assert starts == []
  db.expire_all()
  row = db.get(models.Delegation, h1.id)
  assert (row.delivered_run_id, row.incorporated_run_id) == (None, None)
  assert h1.id in _owed_result_ids(db, h1.parent_chat_id, h1.parent_root_run_id)


def test_an_unstopped_helpers_result_still_wakes_its_idle_parent(
  client, db, schedules, monkeypatch,
):
  h1, _ = _settled_helper(client, db, "never-stopped", "completed")
  starts = _capture_activity_starts(monkeypatch)

  _automatic_wakes(h1.child_chat_id)

  # The captured start records no receipt, so each pass plans the same wake.
  assert {(start["chat_id"], start["activity_id"]) for start in starts} == {
    (h1.parent_chat_id, h1.id),
  }


# --- Recovery is not a resume ---------------------------------------------------------


def _recovered(db, row, run_id, supersedes, reason):
  """A new physical run that carries on ``supersedes`` for ``reason``."""
  previous = db.get(models.ChatRun, supersedes)
  db.add(models.ChatRun(
    id=run_id, root_run_id=previous.root_run_id or previous.id,
    chat_id=row.child_chat_id, status="running", provider=row.provider,
    initiated_by_app_id=previous.initiated_by_app_id,
    started_at=now_naive_utc(),
    continuation_json={"reason": reason, "supersedes_run_token": supersedes},
  ))
  db.commit()


@pytest.mark.parametrize("reason", ["restart", "usage_limit"])
def test_a_recovery_of_the_stopped_run_does_not_lift_the_stop(
  client, db, schedules, monkeypatch, reason,
):
  h1, question_id = _settled_helper(client, db, f"keeps-{reason}", "needs_input")
  root = f"ask-keeps-{reason}"
  straggler = _seed(db, f"parked-{reason}", parent_id=h1.child_chat_id, parent_root=root)
  first_run = f"ask-parked-{reason}"
  starts = _capture_activity_starts(monkeypatch)
  assert _stop(h1.parent_chat_id) == []
  assert _boundary(db, straggler) == first_run

  # The run the Stop held is parked, then carried on by a planned
  # restart or a lifted limit under a new physical run, which then finishes.
  _settle(db, straggler.child_chat_id, first_run, status="interrupted", text="Partway.")
  _recovered(db, straggler, f"resumed-{reason}", first_run, reason)
  _settle(db, straggler.child_chat_id, f"resumed-{reason}", text="Done anyway.")
  _automatic_wakes(straggler.child_chat_id, parents=(h1.child_chat_id,))

  assert starts == []
  db.expire_all()
  assert chat_mod.programmatic_start_blocker(db, straggler.child_chat_id) == "helper_stopped"
  # The writer refuses the same wake when asked directly.
  _clear_boundary(db, h1)
  db.expire_all()
  token = delegations._activity_continuation_run_id(
    db, db.get(models.Delegation, straggler.id),
  )
  assert get_writer().submit(StartActivityContinuation(
    chat_id=h1.child_chat_id, run_token=token, root_run_id=root,
    source_work_id=root, activity_id=straggler.id,
  )).result(timeout=5) == StartContinuationBlocked("activity_unavailable")
  # Nothing rewrote the record, and the result is still owed.
  assert _boundary(db, straggler) == first_run
  assert straggler.id in _owed_result_ids(db, h1.child_chat_id, root)
  assert _open_question_id(db, h1) == question_id


@pytest.mark.parametrize("reason", ["manual", "restart-after-answer"])
def test_an_explicit_resume_still_lifts_the_stop_through_a_later_recovery(
  client, owner_token, db, schedules, reason,
):
  h1, question_id = _settled_helper(client, db, f"lifts-{reason}", "needs_input")
  _stop(h1.parent_chat_id)
  db.expire_all()
  assert chat_mod.programmatic_start_blocker(db, h1.child_chat_id) == "helper_stopped"

  if reason == "manual":
    # The owner's own Resume names the stopped run, and is a decision.
    _recovered(db, h1, "manual-resumed", f"ask-lifts-{reason}", "manual")
    latest = "manual-resumed"
  else:
    # The parent answers; a planned restart then carries that answer run on.
    question = db.get(models.DelegationQuestion, question_id)
    assert _answer(client, owner_token, h1, "Use sqlite.", question_id).status_code == 202
    chat_mod.discard_starting(h1.child_chat_id)
    _settle(db, h1.child_chat_id, question.answer_run_id, status="interrupted", text="Partway.")
    _recovered(db, h1, "answer-resumed", question.answer_run_id, "restart")
    latest = "answer-resumed"

  db.expire_all()
  assert chat_mod.programmatic_start_blocker(db, h1.child_chat_id) is None
  _settle(db, h1.child_chat_id, latest, text="Finished.")
  assert chat_mod.programmatic_start_blocker(db, h1.child_chat_id) is None
  assert delegations.held_at_stop_boundary(db, db.get(models.Delegation, h1.id)) is False


# --- The stopped chat's own gate ------------------------------------------------------


def test_a_wake_cannot_start_a_chat_between_its_stop_and_its_helpers(
  client, db, schedules, monkeypatch,
):
  # The top chat is idle and H1's finished result is owed to it: its own Stop
  # leaves no stopped run behind, and H1 has no boundary until it is reached.
  h1, _ = _settled_helper(client, db, "gated", "completed")
  top, source = h1.parent_chat_id, h1.parent_root_run_id
  starts = _capture_activity_starts(monkeypatch)
  wake_waiting = _waiting_at_gate(monkeypatch, top)
  walk_helpers = delegations.stop_helpers_under
  between = {}

  async def walk(parent_chat_id, **locks):
    # The chat's own Stop has finished and none of its helpers is reached yet.
    between["boundary"] = _boundary(db, h1)
    between["waking"] = asyncio.create_task(delegations._deliver_parent_wake(top, source))
    # The wake takes the chat's gate, which this same Stop still holds.
    await asyncio.wait_for(wake_waiting.wait(), 10)
    between["starts"] = list(starts)
    return await walk_helpers(parent_chat_id, **locks)

  monkeypatch.setattr(delegations, "stop_helpers_under", walk)

  async def exercise():
    outcome = await chat_mod.stop_chat_tree(top, actor="owner")
    woke = await asyncio.wait_for(between["waking"], 10)
    # And a fresh wake straight after the Stop let the gate go.
    return outcome, woke, await delegations._deliver_parent_wake(top, source)

  outcome, woke, again = asyncio.run(exercise())

  assert (between["boundary"], between["starts"]) == (None, [])
  assert outcome.chat.stopped is True
  assert outcome.cancelled == []
  assert (woke, again) == (False, False)
  assert starts == []
  assert _boundary(db, h1) == "ask-gated"


def test_a_wake_planned_before_the_stop_is_refused_by_the_writer_after_it(
  client, db, schedules,
):
  h1, _ = _settled_helper(client, db, "planned", "completed")
  top, source = h1.parent_chat_id, h1.parent_root_run_id
  plan = delegations._plan_parent_wake(top, source)
  assert plan is not None and plan.activity_id == h1.id

  _stop(top)

  assert get_writer().submit(StartActivityContinuation(
    chat_id=top, run_token=plan.run_token, root_run_id=plan.root_run_id,
    source_work_id=plan.source_work_id, activity_id=plan.activity_id,
  )).result(timeout=5) == StartContinuationBlocked("activity_unavailable")
  db.expire_all()
  assert db.get(models.ChatRun, plan.run_token) is None


# --- The shared admission gate ----------------------------------------------------


def test_a_stopped_helper_refuses_every_automatic_start_until_it_is_resumed(
  client, db, schedules,
):
  h1, _ = _settled_helper(client, db, "gate", "needs_input")
  other, _ = _settled_helper(client, db, "gate-other", "needs_input")
  assert chat_mod.programmatic_start_blocker(db, h1.child_chat_id) is None

  _stop(h1.parent_chat_id)

  db.expire_all()
  assert chat_mod.programmatic_start_blocker(db, h1.child_chat_id) == "helper_stopped"
  assert chat_mod.programmatic_start_blocker(db, other.child_chat_id) is None
  # Its own helpers' results name the held parent, not their own state.
  assert delegations.parent_wake_blocker(
    db, h1.child_chat_id, "ask-gate", "ask-gate",
  )[0] == "parent_helper_stopped"
  # The top chat itself is not a helper: its own holds are unchanged.
  assert chat_mod.programmatic_start_blocker(db, h1.parent_chat_id) is None


def test_the_parents_answer_passes_the_stop_but_no_other_hold(client, db, schedules):
  h1, _ = _settled_helper(client, db, "bypass", "needs_input")
  _stop(h1.parent_chat_id)
  db.expire_all()

  assert chat_mod.programmatic_start_blocker(
    db, h1.child_chat_id, explicit_helper_answer=True,
  ) is None
  # An owner question saved in the helper's chat still holds the answer back.
  db.get(models.Chat, h1.child_chat_id).pending_question_id = "saved-card"
  db.commit()
  assert chat_mod.programmatic_start_blocker(
    db, h1.child_chat_id, explicit_helper_answer=True,
  ) == "owner_input"


@pytest.mark.parametrize("fenced", ["neither", "receiving_helper", "result_row"])
def test_the_writer_refuses_a_wake_across_a_stop_boundary(client, db, schedules, fenced):
  # Top -> H1 -> H3, both finished; the wake would start H1 for H3's result.
  h1, _ = _settled_helper(client, db, f"writer-{fenced}", "completed")
  root = f"ask-writer-{fenced}"
  h3 = _finished_child(db, f"writer-child-{fenced}", h1, root)
  _stop(h1.parent_chat_id)
  # Isolate each side of the boundary; the Stop itself records both.
  if fenced != "receiving_helper":
    _clear_boundary(db, h1)
  if fenced != "result_row":
    _clear_boundary(db, h3)
  db.expire_all()
  token = delegations._activity_continuation_run_id(db, db.get(models.Delegation, h3.id))

  result = get_writer().submit(StartActivityContinuation(
    chat_id=h1.child_chat_id, run_token=token, root_run_id=root,
    source_work_id=root, activity_id=h3.id,
  )).result(timeout=5)

  db.expire_all()
  if fenced == "neither":
    assert not isinstance(result, StartContinuationBlocked)
    assert db.get(models.ChatRun, token).status == "running"
    return
  assert result == StartContinuationBlocked(
    "parent_helper_stopped" if fenced == "receiving_helper" else "activity_unavailable",
  )
  assert db.get(models.ChatRun, token) is None
  assert _status(db, h1) == "completed"


# --- Queued rows and answers ---------------------------------------------------------


def test_an_answer_committed_before_the_stop_never_starts_afterwards(
  client, owner_token, db, schedules,
):
  row, question_id = _asked(client, owner_token, db, "committed")
  question = _commit_answer_without_scheduling(db, row, question_id)

  # The committed answer run makes the helper working, so the Stop cancels it.
  assert _stop(row.parent_chat_id) == [row.id]

  db.expire_all()
  assert db.get(models.ChatRun, question.answer_run_id).status == "stopped"
  chat_mod.reconcile_startup_chats(db)
  assert asyncio.run(delegations.recover_unscheduled_helper_answers()) == 0
  assert schedules == []
  assert _status(db, row) == "cancelled"


def test_an_answer_queued_before_the_stop_stays_queued_and_does_not_start(
  client, owner_token, db, schedules, monkeypatch,
):
  row, question_id = _asked(client, owner_token, db, "queued")
  question = db.get(models.DelegationQuestion, question_id)
  _wake_in_asking_root(db, row, "queued-wake", question.root_run_id)
  assert _answer(client, owner_token, row, "Use sqlite.", question_id).status_code == 202
  # That turn ended without its drain, so the answer is still queued.
  chat_mod.discard_starting(row.child_chat_id)
  remove_broadcast(row.child_chat_id)
  chat_mod.reconcile_startup_chats(db)
  assert _status(db, row) == "interrupted"

  assert _stop(row.parent_chat_id) == []

  assert _boundary(db, row) == "queued-wake"
  assert _sweep_idle_queues(monkeypatch) == []
  assert asyncio.run(delegations.recover_unscheduled_helper_answers()) == 0
  assert schedules == []
  assert len(_queued_answers(db, row, question_id)) == 1
  db.expire_all()
  assert db.get(models.ChatRun, question.answer_run_id) is None
  assert delegations.committed_answer_content(db, question) is not None


def test_the_idle_queue_sweep_leaves_a_stopped_helpers_queue_alone(
  client, db, schedules, monkeypatch,
):
  stopped, _ = _settled_helper(client, db, "sweep-stopped", "completed")
  free, _ = _settled_helper(client, db, "sweep-free", "completed")
  for row in (stopped, free):
    chat = db.get(models.Chat, row.child_chat_id)
    chat.pending_messages = [
      {"role": "user", "content": "A queued note.", "cid": f"note-{row.id}", "ts": 1},
    ]
  db.commit()

  _stop(stopped.parent_chat_id)

  assert _sweep_idle_queues(monkeypatch) == [free.child_chat_id]
  db.expire_all()
  queued = db.get(models.Chat, stopped.child_chat_id).pending_messages
  assert [message["cid"] for message in queued] == [f"note-{stopped.id}"]
  assert _status(db, stopped) == "completed"


# --- Explicit resume ---------------------------------------------------------------------


def test_the_parents_answer_after_a_stop_resumes_the_helper_and_its_later_wakes(
  client, owner_token, db, schedules, monkeypatch,
):
  h1, question_id = _settled_helper(client, db, "answered", "needs_input")
  question = db.get(models.DelegationQuestion, question_id)
  kept_below, _ = _settled_helper(
    client, db, "answered-below", "completed",
    parent_id=h1.child_chat_id, parent_root="ask-answered",
  )
  _stop(h1.parent_chat_id)

  response = _answer(client, owner_token, h1, "Use sqlite.", question_id)

  assert response.status_code == 202, response.text
  assert [call["run_token"] for call in schedules] == [question.answer_run_id]
  db.expire_all()
  assert chat_mod.programmatic_start_blocker(db, h1.child_chat_id) is None
  # The answer run finishes; a helper it started afterwards wakes H1 normally.
  chat_mod.discard_starting(h1.child_chat_id)
  _settle(db, h1.child_chat_id, question.answer_run_id, text="Migrated.")
  fresh = _finished_child(db, "answered-fresh", h1, "ask-answered")
  starts = _capture_activity_starts(monkeypatch)
  _automatic_wakes(fresh.child_chat_id, kept_below.child_chat_id)

  woken = [(start["chat_id"], start["activity_id"]) for start in starts]
  assert (h1.child_chat_id, fresh.id) in woken
  # H1's new result is a new run, so it reaches the top chat again too.
  assert (h1.parent_chat_id, h1.id) in woken
  # Resuming H1 did not resume the helper below it that the Stop also kept.
  assert _boundary(db, kept_below) == "ask-answered-below"
  assert chat_mod.programmatic_start_blocker(db, kept_below.child_chat_id) == "helper_stopped"


def test_a_newer_run_lifts_the_stop_and_a_later_stop_fences_that_run(
  client, db, schedules,
):
  h1, _ = _settled_helper(client, db, "later", "completed")
  _stop(h1.parent_chat_id)
  assert _boundary(db, h1) == "ask-later"

  # A follow-up or the owner's own message starts a newer run in the helper.
  db.add(models.ChatRun(
    id="later-explicit", root_run_id="later-explicit", chat_id=h1.child_chat_id,
    status="running", provider=h1.provider, started_at=now_naive_utc(),
    owner_input_at=now_naive_utc(),
  ))
  db.commit()
  assert chat_mod.programmatic_start_blocker(db, h1.child_chat_id) is None
  # The earlier Stop is history: nothing rewrote or cleared its record.
  assert _boundary(db, h1) == "ask-later"

  _settle(db, h1.child_chat_id, "later-explicit", text="Follow-up done.")
  assert chat_mod.programmatic_start_blocker(db, h1.child_chat_id) is None
  _stop(h1.parent_chat_id)

  assert _boundary(db, h1) == "later-explicit"
  assert chat_mod.programmatic_start_blocker(db, h1.child_chat_id) == "helper_stopped"


# --- Restart ------------------------------------------------------------------------------


def test_a_process_restart_does_not_start_anything_a_stop_fenced(
  client, db, schedules, monkeypatch,
):
  h1, question_id = _settled_helper(client, db, "reboot", "needs_input")
  h3 = _finished_child(db, "reboot-child", h1, "ask-reboot")
  _stop(h1.parent_chat_id)
  starts = _capture_activity_starts(monkeypatch)

  # Boot: orphan reconciliation, unstarted helpers, unscheduled answers, then
  # the startup wake pass and the idle queue sweep.
  chat_mod.reconcile_startup_chats(db)
  assert asyncio.run(delegations.reconcile_unstarted_delegations()) == 0
  assert asyncio.run(delegations.recover_unscheduled_helper_answers()) == 0
  _automatic_wakes(h3.child_chat_id, parents=(h1.child_chat_id,))
  assert _sweep_idle_queues(monkeypatch) == []

  assert starts == [] and schedules == []
  assert _boundary(db, h1) == "ask-reboot"
  assert _status(db, h1) == "needs_input"
  assert _open_question_id(db, h1) == question_id


# --- Cancel and delete keep their meaning -------------------------------------------------


def test_an_explicit_cancel_records_no_stop_boundary(client, db, schedules):
  h1, _ = _settled_helper(client, db, "cancelled", "needs_input")
  below = _seed(db, "cancelled-below", parent_id=h1.child_chat_id, parent_root="ask-cancelled")

  assert asyncio.run(delegations.cancel_delegation_execution(h1.id)) is True

  assert (_status(db, h1), _status(db, below)) == ("cancelled", "cancelled")
  assert (_boundary(db, h1), _boundary(db, below)) == (None, None)


# --- Recovery, first runs and the walk itself ---------------------------------------


def _park(db, row, run_id, nonce="approved"):
  """End ``run_id`` in a due planned-restart park its chat opted into."""
  chat_mod.discard_starting(row.child_chat_id)
  remove_broadcast(row.child_chat_id)
  db.expire_all()
  run = db.get(models.ChatRun, run_id)
  run.status = "parked"
  run.park_reason = "restart"
  run.restart_nonce = nonce
  run.parked_until = now_naive_utc() - timedelta(minutes=1)
  run.ended_at = now_naive_utc()
  db.commit()


def _sweep(db):
  db.expire_all()
  return asyncio.run(chat_mod.sweep_reset_parks(db, restart_authorization="approved"))


def _held_and_free_grandchildren(client, db, suffix):
  """Top -> H1 -> H2, stopped; G1 -> G2 under a chat nobody stopped."""
  h1, _ = _settled_helper(client, db, f"held-{suffix}", "completed")
  h2 = _seed(db, f"held-{suffix}-leaf", parent_id=h1.child_chat_id, parent_root=f"ask-held-{suffix}")
  g1, _ = _settled_helper(client, db, f"free-{suffix}", "completed")
  g2 = _seed(db, f"free-{suffix}-leaf", parent_id=g1.child_chat_id, parent_root=f"ask-free-{suffix}")
  return h1, h2, g2


def test_the_park_sweep_does_not_resume_a_held_helper(client, db, schedules):
  # H2 outlived the Stop and was then parked by a planned restart; G2 is the
  # same park under a chat nobody stopped.
  h1, h2, g2 = _held_and_free_grandchildren(client, db, "park")
  assert _stop(h1.parent_chat_id) == []
  _park(db, h2, "ask-held-park-leaf")
  _park(db, g2, "ask-free-park-leaf")
  db.expire_all()
  assert chat_mod.continuation_handoff_for_chat(db, h2.child_chat_id) == {
    "kind": "recovery", "reason": "delegation_barrier",
  }

  _sweep(db)

  assert [call["chat_id"] for call in schedules] == [g2.child_chat_id]
  # The held park is left for a manual Resume, which is a decision.
  db.expire_all()
  assert delegations.latest_run(db, h2.child_chat_id).id == "ask-held-park-leaf"
  assert db.get(models.ChatRun, "ask-held-park-leaf").status == "interrupted"
  assert delegations.held_at_stop_boundary(db, db.get(models.Delegation, h2.id))
  assert not delegations.delegation_recovery_allowed(
    db, child_chat_id=h2.child_chat_id, initiated_by_app_id=None,
  )


def test_the_park_sweep_does_not_reattach_a_held_helpers_committed_successor(
  client, db, monkeypatch,
):
  # Both parks were taken by an earlier sweep whose task creation failed, so
  # each successor run is committed but has no process. Then H1's chat stops.
  h1, h2, g2 = _held_and_free_grandchildren(client, db, "orphan")
  _park(db, h2, "ask-held-orphan-leaf")
  _park(db, g2, "ask-free-orphan-leaf")
  scheduled = []

  def schedule(**kwargs):
    scheduled.append(kwargs["chat_id"])
    chat_mod.discard_starting(kwargs["chat_id"])
    return False

  monkeypatch.setattr(chat_mod, "_schedule_continuation", schedule)
  _sweep(db)
  assert sorted(scheduled) == sorted([h2.child_chat_id, g2.child_chat_id])
  successor = {
    row.id: delegations.latest_run(db, row.child_chat_id).id for row in (h2, g2)
  }
  assert all(run_id.startswith(chat_mod._AUTO_RESUME_RUN_PREFIX) for run_id in successor.values())

  assert _stop(h1.parent_chat_id) == []
  assert _boundary(db, h2) == successor[h2.id]
  scheduled.clear()
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw["chat_id"]) or True,
  )
  _sweep(db)

  assert scheduled == [g2.child_chat_id]
  db.expire_all()
  assert not chat_mod.safe_auto_resume_startup_orphan(
    db, db.get(models.Chat, h2.child_chat_id), db.get(models.ChatRun, successor[h2.id]),
  )
  for row in (h2, g2):
    chat_mod.discard_starting(row.child_chat_id)


def _unstarted(db, suffix, parent, parent_root):
  """A helper of ``parent`` persisted with its startup intent, before any run."""
  row = _seed(db, suffix, parent_id=parent.child_chat_id, parent_root=parent_root)
  db.delete(db.get(models.ChatRun, f"ask-{suffix}"))
  db.get(models.Delegation, row.id).startup_prompt = PROMPT
  db.commit()
  return row


def test_a_helper_stopped_before_its_first_run_starts_only_once_its_parent_resumes(
  client, db, schedules, monkeypatch,
):
  # Top -> H1 (settled) -> H3, spawned in H1's turn but not yet started.
  h1, _ = _settled_helper(client, db, "prerun", "completed")
  h3 = _unstarted(db, "prerun-child", h1, "ask-prerun")
  started = []

  async def start_turn(**kwargs):
    started.append(kwargs["chat_id"])
    return True

  monkeypatch.setattr("app.chat_start.start_programmatic_chat_turn", start_turn)

  assert _stop(h1.parent_chat_id) == []

  assert _boundary(db, h3) == delegations.STOP_BEFORE_FIRST_RUN
  assert _status(db, h3) == "starting"
  db.expire_all()
  assert chat_mod.programmatic_start_blocker(db, h3.child_chat_id) == "helper_stopped"
  # Boot and the periodic repair both leave it, and keep its intent.
  assert asyncio.run(delegations.reconcile_unstarted_delegations()) == 0
  assert started == []
  db.expire_all()
  assert db.get(models.Delegation, h3.id).startup_prompt == PROMPT

  # Resuming H1 (a follow-up starts a newer run) releases what it started.
  _recovered(db, h1, "prerun-followup", "ask-prerun", "manual")
  assert asyncio.run(delegations.reconcile_unstarted_delegations()) == 1
  assert started == [h3.child_chat_id]


def test_a_helper_started_below_a_running_helper_after_the_stop_is_not_held(
  client, db, schedules, monkeypatch,
):
  # Top -> H1 (settled) -> H2, still running its own turn after the Stop,
  # which then starts H4.
  h1, _ = _settled_helper(client, db, "after", "completed")
  h2 = _seed(db, "after-leaf", parent_id=h1.child_chat_id, parent_root="ask-after")
  assert _stop(h1.parent_chat_id) == []
  h4 = _unstarted(db, "after-new", h2, "ask-after-leaf")
  started = []

  async def start_turn(**kwargs):
    started.append(kwargs["chat_id"])
    return True

  db.expire_all()
  assert asyncio.run(delegations.ensure_delegation_started(
    db, db.get(models.Delegation, h4.id), start_turn=start_turn,
  )) is True
  assert started == [h4.child_chat_id]
  assert _boundary(db, h4) is None


def test_a_nested_branch_that_does_not_stop_still_lets_its_siblings_stop(
  client, db, schedules, monkeypatch,
):
  # Top -> W (working) -> A (working, its provider will not stop in time),
  # B (working) and C (finished). A comes first.
  w = _seed(db, "nest")
  a = _seed(db, "nest-a", parent_id=w.child_chat_id, parent_root="ask-nest")
  b = _seed(db, "nest-b", parent_id=w.child_chat_id, parent_root="ask-nest")
  c = _finished_child(db, "nest-c", w, "ask-nest")
  real_stop = chat_mod._stop_chat_for_locked

  async def a_still_draining(chat_id, *args, **kwargs):
    if chat_id == a.child_chat_id:
      return chat_mod.ChatStopOutcome(False)
    return await real_stop(chat_id, *args, **kwargs)

  monkeypatch.setattr(chat_mod, "_stop_chat_for_locked", a_still_draining)
  monkeypatch.setattr(chat_mod, "is_chat_running", lambda chat_id: chat_id == a.child_chat_id)

  # W is not quiescent, so it is neither cancelled nor listed.
  assert _stop(w.parent_chat_id) == []

  assert [_status(db, row) for row in (w, a, b, c)] == [
    "running", "running", "cancelled", "completed",
  ]
  assert [_boundary(db, row) for row in (w, a)] == ["ask-nest", "ask-nest-a"]
  assert _boundary(db, b) == "ask-nest-b"
  assert _boundary(db, c) == "ask-nest-c"


def test_a_direct_helper_that_finishes_while_a_sibling_drains_is_not_reported_cancelled(
  client, db, schedules, monkeypatch,
):
  # Top -> H1, H2, both working when the owner stops the top chat. H2's turn
  # ends on its own while H1 is being stopped.
  h1 = _seed(db, "drain-first")
  h2 = _seed(db, "drain-second", parent_id=h1.parent_chat_id, parent_root=h1.parent_root_run_id)
  real_finish = chat_mod._finish_run

  async def h2_finishes_meanwhile(chat_id, *args, **kwargs):
    if chat_id == h1.child_chat_id:
      _settle(db, h2.child_chat_id, "ask-drain-second", text="Done on my own.")
    return await real_finish(chat_id, *args, **kwargs)

  monkeypatch.setattr(chat_mod, "_finish_run", h2_finishes_meanwhile)

  assert _stop(h1.parent_chat_id) == [h1.id]

  assert (_status(db, h1), _status(db, h2)) == ("cancelled", "completed")
  assert db.get(models.Delegation, h2.id).cancelled_at is None
  assert _boundary(db, h2) == "ask-drain-second"


def test_an_explicit_retry_still_resumes_a_held_parked_helper(client, db, schedules):
  h1, h2, _g2 = _held_and_free_grandchildren(client, db, "retry")
  assert _stop(h1.parent_chat_id) == []
  _park(db, h2, "ask-held-retry-leaf")
  run = db.get(models.ChatRun, "ask-held-retry-leaf")
  run.park_reason = "usage_limit"
  run.parked_until = now_naive_utc() + timedelta(hours=1)
  db.commit()

  # Nothing automatic takes it; the parent's or owner's retry does.
  assert not delegations.delegation_recovery_allowed(
    db, child_chat_id=h2.child_chat_id, initiated_by_app_id=None,
  )
  assert asyncio.run(delegations.retry_limit_park(
    db, db.get(models.Delegation, h2.id), run_token="ask-held-retry-leaf",
  )) is True

  assert [call["chat_id"] for call in schedules] == [h2.child_chat_id]
  assert _boundary(db, h2) is None
  chat_mod.discard_starting(h2.child_chat_id)


def test_a_refused_retry_keeps_the_helpers_stop_hold(
  client, db, schedules, monkeypatch,
):
  h1, h2, _g2 = _held_and_free_grandchildren(client, db, "retry-refused")
  assert _stop(h1.parent_chat_id) == []
  _park(db, h2, "ask-held-retry-refused-leaf")
  run = db.get(models.ChatRun, "ask-held-retry-refused-leaf")
  run.park_reason = "usage_limit"
  run.parked_until = now_naive_utc() + timedelta(hours=1)
  db.commit()
  held = _boundary(db, h2)
  assert held is not None

  async def refuse(*_args, **_kwargs):
    return False

  monkeypatch.setattr(chat_mod, "_auto_resume_chat", refuse)
  assert asyncio.run(delegations.retry_limit_park(
    db, db.get(models.Delegation, h2.id),
    run_token="ask-held-retry-refused-leaf",
  )) is False

  assert schedules == []
  assert _boundary(db, h2) == held


# --- The held helper's own turn end ---------------------------------------------------


def _queue_note(db, row, cid):
  chat = db.get(models.Chat, row.child_chat_id)
  chat.pending_messages = [
    *(chat.pending_messages or []),
    {"role": "user", "content": "A queued note.", "cid": cid, "ts": 1},
  ]
  db.commit()


def _reply(db, row, run_id, text):
  """The run's final reply, as its runner leaves it before the drain."""
  db.expire_all()
  chat = db.get(models.Chat, row.child_chat_id)
  transcript_rows.replace_all(db, chat, [*transcript_rows.history(chat), {
    "id": run_id, "role": "assistant", "blocks": [{"type": "text", "content": text}],
  }])
  db.commit()


@pytest.mark.parametrize("stopped", [True, False])
def test_a_held_helpers_own_turn_end_starts_nothing_and_keeps_its_queue(
  client, db, schedules, monkeypatch, stopped,
):
  # Top -> H1 (settled) -> H2, still running below it when the owner stops
  # the top chat. H2's queue has a row when its own turn ends afterwards.
  suffix = f"drained-{stopped}"
  h1, _ = _settled_helper(client, db, suffix, "completed")
  h2 = _seed(db, f"{suffix}-leaf", parent_id=h1.child_chat_id, parent_root=f"ask-{suffix}")
  ending = f"ask-{suffix}-leaf"
  _queue_note(db, h2, f"note-{suffix}")
  starts = _capture_activity_starts(monkeypatch)
  if stopped:
    assert _stop(h1.parent_chat_id) == []
    assert _boundary(db, h2) == ending

  _reply(db, h2, ending, "Done anyway.")
  next_user, disposition = _drain(h2.child_chat_id, ending)

  db.expire_all()
  queued = [row["cid"] for row in db.get(models.Chat, h2.child_chat_id).pending_messages or []]
  if not stopped:
    assert next_user is not None and next_user["_consumed_cids"] == [f"note-{suffix}"]
    assert disposition is TerminalDisposition.CONTINUATION_PROMOTED
    assert queued == []
    chat_mod.discard_starting(h2.child_chat_id)
    return
  # The run closed as it ended; no next run exists and the row stays queued.
  assert next_user is None
  assert disposition is TerminalDisposition.EMPTY_TERMINAL_CLEARED
  assert queued == [f"note-{suffix}"]
  assert [run.id for run in db.query(models.ChatRun).filter(
    models.ChatRun.chat_id == h2.child_chat_id,
  )] == [ending]
  # Before any reconciliation, the helper reads as settled and still held.
  assert _status(db, h2) == "completed"
  assert chat_mod.programmatic_start_blocker(db, h2.child_chat_id) == "helper_stopped"
  assert _sweep_idle_queues(monkeypatch) == []
  _automatic_wakes(h2.child_chat_id, parents=(h1.child_chat_id,))
  assert starts == [] and schedules == []
  assert h2.id in _owed_result_ids(db, h1.child_chat_id, f"ask-{suffix}")

  # A deliberate resume (a follow-up, the owner's message) starts a newer
  # run; that run's own drain then runs the row that waited.
  _recovered(db, h2, f"{suffix}-followup", ending, "manual")
  _reply(db, h2, f"{suffix}-followup", "Follow-up done.")
  next_user, disposition = _drain(h2.child_chat_id, f"{suffix}-followup")
  assert disposition is TerminalDisposition.CONTINUATION_PROMOTED
  assert next_user["_consumed_cids"] == [f"note-{suffix}"]
  chat_mod.discard_starting(h2.child_chat_id)


@pytest.mark.parametrize("answered", ["after_stop", "before_stop"])
def test_a_held_helper_runs_the_answer_given_after_the_stop_and_keeps_older_rows(
  client, owner_token, db, schedules, answered,
):
  # Top -> H1 (settled) -> H2, which asked H1 and runs again in that root.
  # H2 already has an older row queued when the owner stops the top chat.
  suffix = f"answered-{answered}"
  h1, _ = _settled_helper(client, db, suffix, "completed")
  h2, question_id = _asked(
    client, owner_token, db, f"{suffix}-leaf",
    parent_id=h1.child_chat_id, parent_root=f"ask-{suffix}",
  )
  question = db.get(models.DelegationQuestion, question_id)
  wake = f"{suffix}-wake"
  _wake_in_asking_root(db, h2, wake, question.root_run_id)
  _queue_note(db, h2, f"note-{suffix}")
  answer_cid = delegations.helper_answer_continuation_id(question_id)

  def answer():
    response = _answer(client, owner_token, h2, "Use sqlite.", question_id)
    assert response.status_code == 202, response.text
    assert response.json()["answer_queued"] is True

  if answered == "before_stop":
    answer()
  assert _stop(h1.parent_chat_id) == []
  assert _boundary(db, h2) == wake
  if answered == "after_stop":
    answer()

  _reply(db, h2, wake, "Still waiting.")
  next_user, disposition = _drain(h2.child_chat_id, wake)

  db.expire_all()
  queued = [row["cid"] for row in db.get(models.Chat, h2.child_chat_id).pending_messages]
  assert schedules == []
  if answered == "before_stop":
    # Queued before the Stop: nothing the Stop reached starts by itself.
    assert next_user is None
    assert disposition is TerminalDisposition.EMPTY_TERMINAL_CLEARED
    assert queued == [f"note-{suffix}", answer_cid]
    assert db.get(models.ChatRun, question.answer_run_id) is None
    assert chat_mod.programmatic_start_blocker(db, h2.child_chat_id) == "helper_stopped"
    return
  # The parent's answer after the Stop resumes H2 as promised, alone: the
  # older row stays queued, and the answer's run lifts the hold.
  assert disposition is TerminalDisposition.CONTINUATION_PROMOTED
  assert next_user["_consumed_cids"] == [answer_cid]
  assert queued == [f"note-{suffix}"]
  assert db.get(models.ChatRun, question.answer_run_id).status == "running"
  # The run claimed the answer's resume in the commit that started it.
  assert _resume(db, h2) is None
  assert chat_mod.programmatic_start_blocker(db, h2.child_chat_id) is None
  chat_mod.discard_starting(h2.child_chat_id)


def _held_and_answered(client, owner_token, db, suffix):
  """Top -> H1 (settled) -> H2, held by the top's Stop while it runs in its
  asking root, with an older row queued and then the parent's answer."""
  h1, _ = _settled_helper(client, db, suffix, "completed")
  h2, question_id = _asked(
    client, owner_token, db, f"{suffix}-leaf",
    parent_id=h1.child_chat_id, parent_root=f"ask-{suffix}",
  )
  question = db.get(models.DelegationQuestion, question_id)
  wake = f"{suffix}-wake"
  _wake_in_asking_root(db, h2, wake, question.root_run_id)
  _queue_note(db, h2, f"note-{suffix}")
  assert _stop(h1.parent_chat_id) == []
  response = _answer(client, owner_token, h2, "Use sqlite.", question_id)
  assert response.status_code == 202, response.text
  assert response.json()["answer_queued"] is True
  assert _resume(db, h2) == question_id
  return h1, h2, question, wake


def _resume(db, row):
  db.expire_all()
  return db.get(models.Delegation, row.id).stop_resume_question_id


def _queue(db, row):
  db.expire_all()
  chat = db.get(models.Chat, row.child_chat_id)
  return chat.pending_messages or [], chat.pending_revision


async def _stop_while_the_drain_waits_on_the_writer(chat_id, ending, parent_chat_id):
  """The held helper's drain has submitted its admission; the writer has not
  run it when the parent's Stop arrives, and runs it only after the Stop
  returned."""
  from app.chat_writer import Barrier, PromotePending
  writer = get_writer()
  writer.pause_for_test()
  # The consumer passes its gate once more; this lets it reach the gate.
  writer.submit(Barrier()).result(timeout=5)
  try:
    drain = asyncio.create_task(chat_mod._drain_and_release(
      None, chat_id, None, f"next-{ending}",
      ending_run_token=ending, ending_status="completed",
    ))
    for _ in range(500):
      if any(isinstance(cmd, PromotePending) for cmd in list(writer._q.queue)):
        break
      await asyncio.sleep(0.01)
    else:
      raise AssertionError("the drain never submitted its admission")
    stopped = await delegations.stop_helpers_under(parent_chat_id)
    assert not drain.done()
  finally:
    writer.resume_for_test()
  next_user, _messages, _session, disposition = await drain
  return stopped, next_user, disposition


@pytest.mark.parametrize("writer", ["ready", "delayed"])
def test_a_stop_after_the_answer_withdraws_its_resume_and_keeps_every_row(
  client, owner_token, db, schedules, writer,
):
  h1, h2, question, wake = _held_and_answered(
    client, owner_token, db, f"restopped-{writer}",
  )
  answer_cid = delegations.helper_answer_continuation_id(question.id)
  note = f"note-restopped-{writer}"
  _reply(db, h2, wake, "Still waiting.")

  if writer == "delayed":
    # The drain's admission is already in the writer's queue when the Stop
    # arrives, and the writer runs it only after the Stop returned. The
    # Stop needs no writer, and the admission it overtook starts nothing.
    stopped, next_user, disposition = asyncio.run(
      _stop_while_the_drain_waits_on_the_writer(
        h2.child_chat_id, wake, h1.parent_chat_id,
      ),
    )
    assert stopped == []
  else:
    # A second Stop before the answer started: it is no resume any more.
    assert _stop(h1.parent_chat_id) == []
    assert _resume(db, h2) is None
    rows, revision = _queue(db, h2)
    assert [row["cid"] for row in rows] == [note, answer_cid]
    # Stopping again with nothing authorized in between changes nothing.
    assert _stop(h1.parent_chat_id) == []
    assert _queue(db, h2) == (rows, revision)
    next_user, disposition = _drain(h2.child_chat_id, wake)

  assert next_user is None
  assert disposition is TerminalDisposition.EMPTY_TERMINAL_CLEARED
  assert schedules == []
  assert _boundary(db, h2) == wake
  assert _resume(db, h2) is None
  assert [row["cid"] for row in _queue(db, h2)[0]] == [note, answer_cid]
  assert db.get(models.ChatRun, question.answer_run_id) is None
  assert chat_mod.programmatic_start_blocker(db, h2.child_chat_id) == "helper_stopped"


def test_a_stop_after_the_answer_started_records_that_run(
  client, owner_token, db, schedules,
):
  # The admission commits first: the answer's run is the one the Stop holds.
  h1, h2, question, wake = _held_and_answered(client, owner_token, db, "started")
  _reply(db, h2, wake, "Still waiting.")
  next_user, disposition = _drain(h2.child_chat_id, wake)
  assert disposition is TerminalDisposition.CONTINUATION_PROMOTED
  assert _resume(db, h2) is None

  assert _stop(h1.parent_chat_id) == []

  assert _boundary(db, h2) == question.answer_run_id
  assert [row["cid"] for row in _queue(db, h2)[0]] == ["note-started"]
  chat_mod.discard_starting(h2.child_chat_id)


def _provider_admitted(chat_id, run_token):
  """The durable gate every provider entry crosses (`AdmitProviderExecution`)."""
  from app.chat_writer import AdmitProviderExecution
  try:
    get_writer().submit(AdmitProviderExecution(
      chat_id=chat_id, run_token=run_token,
    )).result(timeout=5)
  except Exception:
    return False
  return True


def test_a_stop_after_the_answer_claimed_its_run_keeps_it_from_its_provider(
  client, owner_token, db, schedules,
):
  h1, h2, question, wake = _held_and_answered(client, owner_token, db, "claimed")
  # The drain claims the answer and commits its run; nothing has launched it.
  _reply(db, h2, wake, "Still waiting.")
  next_user, disposition = _drain(h2.child_chat_id, wake)
  assert disposition is TerminalDisposition.CONTINUATION_PROMOTED
  answer_run = next_user["_run_token"]
  assert answer_run == question.answer_run_id

  # A Stop of H1 now reaches H2 as a working direct helper: it is cancelled
  # and reported, and the launch that follows finds no run it may enter.
  assert _stop(h1.child_chat_id) == [h2.id]

  db.expire_all()
  run = db.get(models.ChatRun, answer_run)
  assert run.status == "stopped"
  assert run.provider_execution_admitted is False
  assert not _provider_admitted(h2.child_chat_id, answer_run)
  assert schedules == []


def test_top_stop_keeps_a_claimed_nested_answer_outside_its_cancellation_scope(
  client, owner_token, db, schedules,
):
  h1, h2, question, wake = _held_and_answered(client, owner_token, db, "nested-claim")
  _reply(db, h2, wake, "Still waiting.")
  next_user, disposition = _drain(h2.child_chat_id, wake)
  assert disposition is TerminalDisposition.CONTINUATION_PROMOTED
  answer_run = next_user["_run_token"]
  assert answer_run == question.answer_run_id

  # H1 settled before the top chat stopped. Stop records a hold through H1,
  # but it has never cancelled an already-claimed H2 run below that helper.
  assert _stop(h1.parent_chat_id) == []
  db.expire_all()
  run = db.get(models.ChatRun, answer_run)
  assert run.status == "running"
  assert run.provider_execution_admitted is False
  assert _provider_admitted(h2.child_chat_id, answer_run)


@pytest.mark.parametrize("hold", [None, "restart", "restopped"])
def test_the_idle_sweep_after_an_interrupt_runs_only_the_answer_given_after_the_stop(
  client, owner_token, db, schedules, monkeypatch, hold,
):
  suffix = f"swept-{hold}"
  h1, h2, question, wake = _held_and_answered(client, owner_token, db, suffix)
  answer_cid = delegations.helper_answer_continuation_id(question.id)
  # The turn ends without its drain (a crash); boot leaves the queue alone.
  chat_mod.discard_starting(h2.child_chat_id)
  remove_broadcast(h2.child_chat_id)
  chat_mod.reconcile_startup_chats(db)
  db.expire_all()
  assert db.get(models.ChatRun, wake).status == "interrupted"
  if hold == "restart":
    # Any other hold still keeps the answer queued.
    db.get(models.ChatRun, wake).park_reason = "restart"
    db.commit()
  elif hold == "restopped":
    assert _stop(h1.parent_chat_id) == []

  started = _sweep_idle_queues(monkeypatch)

  queued = [row["cid"] for row in _queue(db, h2)[0]]
  if hold is not None:
    assert started == [] and schedules == []
    assert queued == [f"note-{suffix}", answer_cid]
    assert db.get(models.ChatRun, question.answer_run_id) is None
    return
  assert started == [h2.child_chat_id]
  assert [call["next_user"]["_consumed_cids"] for call in schedules] == [[answer_cid]]
  assert [call["next_user"]["_run_token"] for call in schedules] == [
    question.answer_run_id,
  ]
  assert queued == [f"note-{suffix}"]
  assert db.get(models.ChatRun, question.answer_run_id).status == "running"
  assert chat_mod.programmatic_start_blocker(db, h2.child_chat_id) is None
  chat_mod.discard_starting(h2.child_chat_id)


@pytest.mark.parametrize("resume", ["running", "settled"])
def test_a_resumed_parent_counts_a_helper_stopped_before_its_first_run_as_its_handoff(
  client, db, schedules, resume,
):
  # Top -> H1 (settled) -> H3, spawned in H1's turn but not yet started.
  h1, _ = _settled_helper(client, db, f"handoff-{resume}", "completed")
  h3 = _unstarted(db, f"handoff-{resume}-child", h1, f"ask-handoff-{resume}")
  assert _stop(h1.parent_chat_id) == []
  assert _boundary(db, h3) == delegations.STOP_BEFORE_FIRST_RUN

  def self_resuming():
    db.expire_all()
    return [
      row.id for row, _status in
      delegations._self_resuming_helper_rows(db, {h1.child_chat_id})
    ]

  assert self_resuming() == []

  # A follow-up resumes H1; before any reconciliation starts H3, H1's
  # projection already counts H3 as the work that will come back to it.
  _recovered(db, h1, f"handoff-{resume}-followup", f"ask-handoff-{resume}", "manual")
  if resume == "settled":
    _settle(db, h1.child_chat_id, f"handoff-{resume}-followup", text="Waiting.")
  assert not delegations.held_at_stop_boundary(db, db.get(models.Delegation, h3.id))
  assert self_resuming() == [h3.id]


# --- The global Stop ---------------------------------------------------------------------


def test_a_global_stop_reaches_only_helper_trees_with_live_work(
  client, db, schedules, monkeypatch,
):
  # An idle tree: its helper finished and its result was delivered.
  idle, _ = _settled_helper(client, db, "global-idle", "completed")
  db.get(models.Delegation, idle.id).delivered_run_id = "ask-global-idle"
  db.commit()
  # A live tree, nested: Top -> A -> B, both still working.
  live = _seed(db, "global-live")
  nested = _seed(
    db, "global-live-leaf", parent_id=live.child_chat_id, parent_root="ask-global-live",
  )

  # Each live tree is walked once, from its outermost chat.
  others = chat_mod._other_helper_parents(set())
  assert live.parent_chat_id in others
  assert live.child_chat_id not in others
  assert idle.parent_chat_id not in others

  async def one_chat_stopped(chat_id, **_kwargs):
    return chat_mod.ChatTreeStopOutcome(chat_mod.ChatStopOutcome(True), [])

  monkeypatch.setattr(chat_mod, "_global_stop_targets", lambda: {"elsewhere"})
  monkeypatch.setattr(chat_mod, "_stop_chat_tree_for", one_chat_stopped)
  outcome = asyncio.run(chat_mod.stop_chat_tree())

  assert live.id in outcome.cancelled
  assert (_status(db, live), _status(db, nested)) == ("cancelled", "cancelled")
  assert _boundary(db, idle) is None
