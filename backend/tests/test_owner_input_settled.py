"""What the agent hears about requests settled since its last turn.

The rows record what the owner answered, and who closed a request; the next
turn start, a compaction restore and the tool's list hand that back as data
until a turn that saw it completes.
"""
import json

import pytest

from app import models, owner_input_requests as requests
from app.chat_writer import get_writer
from app.database import SessionLocal
from tests import owner_input_fixtures as inputs
from tests.owner_input_fixtures import isolated_restart_source, no_wake, run_auth  # noqa: F401


QUESTION = {"prompt": "How formal should the changelog be?"}


def _settled_block(context: str) -> list[dict]:
  return json.loads(context.rsplit("<settled_owner_requests>", 1)[1].split(
    "</settled_owner_requests>", 1)[0])


def _context(chat_id: str) -> str:
  with SessionLocal() as session:
    return requests.build_open_requests_context(session, chat_id)


@pytest.mark.asyncio
async def test_an_owner_answer_reaches_the_next_turn_until_a_turn_completes(
  client, chat, db, auth, run_auth, monkeypatch, no_wake,
):
  inputs.add(client, chat.id, run_auth, "publish", **inputs.APPROVAL)
  inputs.add(client, chat.id, run_auth, "tone", **QUESTION)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  answered = inputs.answer(client, auth, chat.id, inputs.item("publish", selected=["0"]))
  assert answered.status_code == 202, answered.text
  approval_id = inputs.request_row("publish").id
  expected = {
    "key": "publish", "id": approval_id, "kind": "approval", "status": "answered",
    "settled_by": "owner", "answer": {"selected": [{"id": "0", "label": "Publish"}]},
    "option_chosen": True,
  }

  # The next turn starts with it, beside what is still open.
  inputs.start_turn(chat.id, "next-turn")
  context = _context(chat.id)
  assert '"key":"tone"' in context.split("The <settled_owner_requests>")[0]
  assert "an approval's choice is the selected option label" in context
  assert _settled_block(context) == [expected]
  listed = inputs.edit(client, chat.id, inputs.agent_auth(db, chat.id, "next-turn"),
                       op="list").json()
  assert listed["settled"] == [expected]

  # A turn parked before its agent started also ends "completed", but nobody
  # saw the answer: the retry still gets it.
  await inputs.complete_turn(chat.id, monkeypatch, "next-turn")
  with SessionLocal() as session:
    assert session.get(models.ChatRun, "next-turn").status == "completed"
  assert _settled_block(_context(chat.id)) == [expected]

  # Once a turn that saw it completes, it is no longer reported.
  inputs.start_turn(chat.id, "retry")
  with SessionLocal() as session:
    session.get(models.ChatRun, "retry").provider_execution_admitted = True
    session.commit()
  await inputs.complete_turn(chat.id, monkeypatch, "retry")
  with SessionLocal() as session:
    assert requests.settled_since_last_turn(session, chat.id) == []
  assert "<settled_owner_requests>" not in _context(chat.id)


@pytest.mark.asyncio
async def test_a_platform_withdrawal_is_reported_with_its_reason(
  client, chat, db, run_auth, monkeypatch,
):
  from app.agent_work_claims import finish_work

  inputs.add(client, chat.id, run_auth, "publish", **inputs.APPROVAL)
  with SessionLocal() as session:
    owner = session.query(models.Owner).first()
    finish_work(session, owner_id=owner.id, chat_id=chat.id,
                work_key=inputs.APPROVAL["work_key"], outcome="Not needed.", release=True)

  # Releasing the claim withdrew the approval; the next turn hears why.
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  inputs.start_turn(chat.id, "next-turn", owner_input=False)

  context = _context(chat.id)
  assert "<open_owner_requests>" not in context
  [report] = _settled_block(context)
  assert report["key"] == "publish" and report["status"] == "withdrawn"
  assert report["settled_by"] == "platform" and report["option_chosen"] is False
  assert "released: Not needed." in report["reason"]


def test_an_agents_own_resolve_and_withdrawal_are_attributed_to_it(client, chat, run_auth):
  inputs.add(client, chat.id, run_auth, "tone", **QUESTION)
  inputs.add(client, chat.id, run_auth, "target", prompt="Staging or production?")
  inputs.edit(client, chat.id, run_auth, op="resolve", key="tone", answer="Casual",
              source="owner_message", reason="Owner wrote: keep it casual.")
  inputs.edit(client, chat.id, run_auth, op="withdraw", key="target",
              reason="The release was cancelled.")

  settled = inputs.edit(client, chat.id, run_auth, op="list").json()["settled"]

  assert [(row["key"], row["status"], row["settled_by"], row.get("answer"), row["reason"])
          for row in settled] == [
    ("tone", "answered", "agent:owner_message", {"text": "Casual"},
     "Owner wrote: keep it casual."),
    ("target", "withdrawn", "agent", None, "The release was cancelled."),
  ]


def test_the_settled_rows_stay_within_their_share_of_the_block(chat, db):
  for index in range(requests.SETTLED_SHOWN + 2):
    requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None,
                         key=f"q-{index}", spec={"prompt": f"Question {index}?"})
    requests.withdraw(db, chat_id=chat.id, ref=f"q-{index}", reason="x" * 450)

  context = requests.build_open_requests_context(db, chat.id)

  rows = _settled_block(context)
  body = context.rsplit("<settled_owner_requests>", 1)[1].split("</settled_owner_requests>")[0]
  assert len(body) <= requests.SETTLED_CONTEXT_CHARS
  # Newest last; the oldest are left out first, and the cut is said.
  assert rows[-1]["key"] == f"q-{requests.SETTLED_SHOWN + 1}"
  assert "owner_input with op list shows them whole" in context
  with SessionLocal() as session:
    assert len(requests.settled_since_last_turn(session, chat.id)) == requests.SETTLED_SHOWN


@pytest.mark.parametrize("card_first", [
  pytest.param(False, id="queued-before-the-card"),
  pytest.param(True, id="queued-after-the-card-commit-before-the-run-ended"),
])
def test_a_queued_message_is_framed_as_written_past_the_card_only_once_the_card_showed(
  chat, db, run_auth, monkeypatch, card_first,
):
  import asyncio

  from app.broadcast import create_broadcast, remove_broadcast
  from app.chat_event_sink import ChatEventSink
  from app.chat_writer import AppendPending

  requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None,
                       key="tone", spec=QUESTION)
  asking = inputs.asking_run_id(chat)
  if card_first:
    sink = ChatEventSink(create_broadcast(chat.id), chat.id, run_token=asking)
    inputs.publish_now(sink)
    remove_broadcast(chat.id)
  get_writer().submit(AppendPending(chat_id=chat.id, owner_input=True, user_msg={
    "role": "user", "content": "Use staging", "ts": 5})).result(timeout=5)

  # The turn end promotes the queued message into the next turn.
  asyncio.run(inputs.complete_turn(chat.id, monkeypatch, asking))

  with SessionLocal() as session:
    turn = session.query(models.ChatRun).filter(
      models.ChatRun.chat_id == chat.id, models.ChatRun.id != asking).one()
    assert turn.owner_input_at is not None
    assert requests.owner_wrote_past_open_card(session, chat.id, turn.id) is card_first