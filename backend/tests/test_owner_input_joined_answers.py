"""Answers given while a reply is being written join that reply.

They used to wait behind it, so the reply went on growing above answers it had
not read. They travel as a typed mid-turn message does: queued first, then
handed to the running turn, whose steer cut puts them in the transcript where
they were given, with the rest of the reply below.
"""
import pytest
from claude_agent_sdk import UserMessage

from app import models
from app.broadcast import create_broadcast, remove_broadcast
from app.chat_event_sink import ChatEventSink
from app.database import SessionLocal
from app.owner_input_requests import build_open_requests_context
from app.runner_registry import registry
from tests import owner_input_fixtures as inputs
from tests.owner_input_fixtures import isolated_restart_source, no_wake, run_auth  # noqa: F401


class _Client:
  async def query(self, prompt):
    async for _ in prompt:
      pass


@pytest.fixture
def busy(chat, db, client, run_auth, monkeypatch):
  """The chat's requests are shown and a later turn is running on Claude.

  Called as ``await busy(goal_id=...)``; ``goal_id`` is the requests' Goal."""
  chat_id = chat.id

  async def start(*, asked_for=None, working_on=None):
    from app.claude_sdk_runner import ActiveClaudeClient

    for goal_id in {asked_for, working_on} - {None}:
      db.add(models.ChatGoal(id=goal_id, chat_id=chat_id, objective=f"Finish {goal_id}", status="open"))
    asking = db.get(models.ChatRun, inputs.asking_run_id(chat))
    asking.goal_id = asked_for
    db.commit()
    inputs.add(client, chat_id, run_auth, "publish", **inputs.APPROVAL)
    inputs.add(client, chat_id, run_auth, "tone", **inputs.QUESTION)
    await inputs.complete_turn(chat_id, monkeypatch, inputs.asking_run_id(chat))
    inputs.start_turn(chat_id, "busy-turn")
    with SessionLocal() as session:
      row = session.get(models.Chat, chat_id)
      row.provider = "claude"
      session.get(models.ChatRun, "busy-turn").goal_id = working_on
      session.commit()
    monkeypatch.setattr("app.routes.chats_stream.is_chat_running", lambda _id: True)
    handle = ActiveClaudeClient(_Client(), chat_id=chat_id)
    handle.mark_ready()
    registry.register(handle)
    sink = ChatEventSink(create_broadcast(chat_id), chat_id, run_token="busy-turn")
    sink.publish({"type": "text", "content": "Checking the balance."})
    return handle, sink

  yield start
  remove_broadcast(chat_id)


async def _read_by_the_agent(handle, sink):
  for attempt in list(handle._steers.values()):
    await handle.consume_steer(UserMessage(content=attempt.text, uuid=attempt.uuid), sink)


def _pending(chat_id):
  with SessionLocal() as session:
    return list(session.get(models.Chat, chat_id).pending_messages or [])


def _run(run_id="busy-turn"):
  with SessionLocal() as session:
    run = session.get(models.ChatRun, run_id)
    session.expunge(run)
    return run


def _told_again(chat_id):
  with SessionLocal() as session:
    return '"key":"publish"' in build_open_requests_context(session, chat_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("ends, told_again", [("completed", False), ("failed", True)])
async def test_answers_given_mid_reply_sit_where_they_were_given(
  client, auth, chat, busy, ends, told_again,
):
  chat_id = chat.id
  handle, sink = await busy()

  response = inputs.answer(client, auth, chat_id, inputs.item("publish", selected=["0"]))

  assert response.status_code == 202, response.text
  # Durable in the queue until the agent has read them, and only then moved.
  assert response.json()["answer_turn"] == "queued"
  assert [row["kind"] for row in _pending(chat_id)] == ["continuation"]
  [attempt] = handle._steers.values()
  assert "Chose: Publish" in attempt.text
  # The owner's words, as if typed: read as soon as a typed message would be.
  assert attempt.from_person

  await _read_by_the_agent(handle, sink)
  sink.publish({"type": "text", "content": "Publishing now."})
  await sink.finalize()

  assert _pending(chat_id) == []
  tail = inputs.transcript(chat_id)[1][-3:]
  assert [row["role"] for row in tail] == ["assistant", "user", "assistant"]
  assert tail[0]["blocks"][-1]["content"] == "Checking the balance."
  assert tail[1]["owner_answers"][0]["key"] == "publish"
  assert tail[2]["blocks"][-1]["content"] == "Publishing now."

  # A turn that completes with them is not followed by one told to act on
  # them again; one that broke off is.
  with SessionLocal() as session:
    session.get(models.ChatRun, "busy-turn").status = ends
    session.commit()
  assert _told_again(chat_id) is told_again


@pytest.mark.asyncio
async def test_a_reply_outside_any_goal_takes_on_the_goal_its_answers_resume(client, auth, chat, busy):
  chat_id = chat.id
  handle, sink = await busy(asked_for="release")

  assert inputs.answer(client, auth, chat_id, inputs.item("publish", selected=["0"])).status_code == 202
  [attempt] = handle._steers.values()
  assert "Finish release" in attempt.text
  assert _run().goal_id is None, "taken on only once the agent has the answers"
  await _read_by_the_agent(handle, sink)

  assert (_run().goal_id, _run().goal_objective) == ("release", "Finish release")


@pytest.mark.asyncio
async def test_the_goal_is_still_told_when_the_reply_could_not_take_it_on(
  client, auth, chat, busy, monkeypatch,
):
  chat_id = chat.id
  handle, sink = await busy(asked_for="release")

  def claim_changed(_db, _run):
    raise ValueError("The claim changed during Goal adoption.")

  monkeypatch.setattr("app.agent_work_claims.stage_adopt_pre_goal_claims", claim_changed)
  assert inputs.answer(client, auth, chat_id, inputs.item("publish", selected=["0"])).status_code == 202
  await _read_by_the_agent(handle, sink)

  assert (_pending(chat_id), _run().goal_id) == ([], None)
  with SessionLocal() as session:
    session.get(models.ChatRun, "busy-turn").status = "completed"
    session.commit()
  assert _told_again(chat_id)


@pytest.mark.asyncio
async def test_answers_for_another_goal_wait_for_their_own_turn(client, auth, chat, busy):
  chat_id = chat.id
  handle, _sink = await busy(asked_for="release", working_on="garden")

  assert inputs.answer(client, auth, chat_id, inputs.item("publish", selected=["0"])).status_code == 202

  assert not handle._steers
  assert [row["goal_id"] for row in _pending(chat_id)] == ["release"]
