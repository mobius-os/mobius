"""Notes of an agent with the owner's whole reach never reach a shared
project's room: a helper from before the project was shared may still send
them. They stay stored and reach the chat once the owner trusts the project
again. Nor does such a helper's question keep the chat's Goal open."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app import agent_coordination, chat as chat_mod, chat_start, delegations, models
from app.chat_writer import PromotePending, create_chat, get_writer
from app.goal_plans import EARLIER_HELPER
from app.runner_registry import registry
from app.schema_migrations import _add_chat_run_room
from tests.goal_fixtures import persist_goal_fixture
from tests.test_delegation_questions import (  # noqa: F401 (schedules is a fixture)
  _ask, _asked, _bearer, _helper_token, _seed as _asking_helper, _settle, schedules,
)
from tests.test_helper_owner_messages import _seed as _seed_helper
from tests.test_project_guest_chats import _open
from tests.test_project_agent_access import (
  PACKAGES, _guest_room_key, _project, _room_key, _run_turn, _share, _trust, _unshare,
)

SECRET = "SECRET from the owner's other files"


def _chat_and_helper(client, auth, db):
  """A private project's chat with a helper still working."""
  project = _project(client, auth)
  helper = _seed_helper(db, "earlier", child_status="running")
  chat = db.get(models.Chat, helper.parent_chat_id)
  chat.project_id = project["id"]
  db.commit()
  return project, chat, _bearer(_helper_token(db, helper, "child-run-earlier"))


def _send(client, sender, body, *recipients, **options):
  sent = client.post("/api/agent-coordination/messages", headers=sender, json={
    "recipients": list(recipients), "kind": "finding", "body": body, **options})
  assert sent.status_code == 200, sent.text
  return sent.json()


def _from_room(client, db, project, body, *recipients, **options):
  """A note from another of the project's agents, in its room."""
  key, _chat, run = _room_key(db, project["id"], "edit", "ask", PACKAGES, "web")
  run.room_project_id = project["id"]
  db.commit()
  return _send(client, _bearer(key), body, *recipients, **options)


@pytest.mark.asyncio
async def test_an_earlier_helpers_notes_wait_until_the_project_is_trusted(client, auth, db, monkeypatch):
  project, chat, helper = _chat_and_helper(client, auth, db)
  _send(client, helper, f"{SECRET}, sent before", chat.id)
  member = _share(client, auth, project["id"])
  told = _send(client, helper, f"{SECRET}, sent after", chat.id)
  assert told["unreachable"] == [chat.id] and told["queued"] == []
  assert "trusts it again" in told["unreachable_reasons"][chat.id]
  _send(client, helper, f"{SECRET}, to everyone", broadcast=True)
  assert _from_room(client, db, project, "The header is done.", chat.id)["queued"] == [chat.id]

  shared = await _run_turn(chat.id, monkeypatch)
  assert "The header is done." in shared["user_message"]
  assert "SECRET" not in shared["user_message"]
  again = await _run_turn(chat.id, monkeypatch, ts=2)
  assert "header is done" not in again["user_message"] and "SECRET" not in again["user_message"]
  db.expire_all()
  assert {run.room_project_id for run in db.query(models.ChatRun).filter_by(chat_id=chat.id)} == {
    None, project["id"]}

  _unshare(client, auth, project["id"], member)
  _trust(client, auth, project["id"])
  # Nothing the room passed over is lost, and nothing it got comes twice.
  trusted = await _run_turn(chat.id, monkeypatch, ts=3)
  for when in ("sent before", "sent after", "to everyone"):
    assert f"{SECRET}, {when}" in trusted["user_message"]
  assert "header is done" not in trusted["user_message"]
  last = await _run_turn(chat.id, monkeypatch, ts=4)
  assert "SECRET" not in last["user_message"]


@pytest.mark.asyncio
async def test_a_long_wait_list_arrives_over_several_turns(client, auth, db, monkeypatch):
  project, chat, helper = _chat_and_helper(client, auth, db)
  member = _share(client, auth, project["id"])
  count = agent_coordination.MAX_CONTEXT_MESSAGES + 3
  for number in range(count):
    _send(client, helper, f"Finding <{number}>", chat.id)
  _from_room(client, db, project, "The header is done.", chat.id)
  await _run_turn(chat.id, monkeypatch)
  _unshare(client, auth, project["id"], member)
  _trust(client, auth, project["id"])
  got = [(await _run_turn(chat.id, monkeypatch, ts=ts))["user_message"] for ts in (2, 3, 4)]
  assert [sum(message.count(f"Finding \\u003c{number}\\u003e") for message in got)
          for number in range(count)] == [1] * count
  assert "Finding" not in got[2] and "header is done" not in "".join(got)


def test_a_room_cannot_open_an_earlier_helpers_note(client, auth, db):
  project, chat, helper = _chat_and_helper(client, auth, db)
  note = _send(client, helper, SECRET, chat.id)["messages"][0]["id"]
  _share(client, auth, project["id"])
  key, _chat, run = _room_key(db, project["id"], "edit", "ask", PACKAGES, "web", chat=chat)
  path = "/api/agent-coordination/messages/"
  assert client.get(path + note, headers=_bearer(key)).status_code == 404
  own = _from_room(client, db, project, "The header is done.", chat.id)["messages"][0]["id"]
  assert client.get(path + own, headers=_bearer(key)).json()["body"] == "The header is done."
  # People read the chat's mail as before.
  assert client.get(f"/api/agent-coordination/chats/{chat.id}/messages/{note}", headers=auth).json()["body"] == SECRET


def test_a_member_reads_no_earlier_helpers_note_in_their_own_chat(client, auth, db):
  project, _chat, helper = _chat_and_helper(client, auth, db)
  _send(client, helper, SECRET, broadcast=True)
  _guest, guest_chat, sam = _guest_room_key(client, auth, db, project["id"])
  _from_room(client, db, project, "The header is done.", broadcast=True)
  _session, embed = _open(client, project["id"], guest_chat.id, sam)
  chat = f"/api/agent-coordination/chats/{guest_chat.id}"
  for path in (chat, f"{chat}/history"):
    seen = client.get(path, headers=embed)
    assert "The header is done." in seen.text and "SECRET" not in seen.text
  hidden = db.query(models.AgentCoordinationMessage).filter_by(from_chat_id="child-earlier").one()
  assert client.get(f"{chat}/messages/{hidden.id}", headers=embed).status_code == 404


def test_an_earlier_helper_interrupts_no_shared_chat(client, auth, db, monkeypatch):
  project, chat, helper = _chat_and_helper(client, auth, db)
  run = db.get(models.ChatRun, "parent-root-earlier")
  run.status = "running"
  db.commit()
  steers = []

  async def steer(_provider, _chat_id, content, *_args):
    steers.append(content)
    return True

  monkeypatch.setattr("app.chat_steering.has_live_steerable_turn", lambda *_args: True)
  monkeypatch.setattr("app.chat_steering.steer_into_active_turn", steer)
  _share(client, auth, project["id"])
  run.room_project_id = project["id"]
  db.commit()
  registry.mark_starting(chat.id)
  told = _send(client, helper, SECRET, chat.id, delivery="interrupt")
  assert told["interrupt_requested"] == [] and told["unreachable"] == [chat.id]
  assert steers == []
  sent = _from_room(client, db, project, "The header is done.", chat.id, delivery="interrupt")
  assert sent["interrupt_requested"] == [chat.id]
  [content] = steers
  assert "The header is done." in content and "SECRET" not in content


def test_an_earlier_helper_wakes_no_shared_chat(client, auth, db, monkeypatch):
  project, chat, helper = _chat_and_helper(client, auth, db)
  run = db.get(models.ChatRun, "parent-root-earlier")
  run.goal_id, run.goal_objective = "goal", "Build the site"
  persist_goal_fixture(db, run)
  db.commit()
  wakes = []

  async def wake(**kwargs):
    wakes.append(kwargs)
    return True

  monkeypatch.setattr(chat_start, "start_programmatic_chat_turn", wake)
  monkeypatch.setattr(
    agent_coordination, "paused_goal_run", lambda *_args: SimpleNamespace(id=run.id, goal_id="goal"))
  _share(client, auth, project["id"])
  told = _send(client, helper, SECRET, chat.id, delivery="interrupt")
  assert told["unreachable"] == [chat.id] and wakes == []
  _from_room(client, db, project, "The footer is done.", chat.id, delivery="interrupt")
  assert len(wakes) == 1


@pytest.mark.asyncio
async def test_a_note_queued_before_sharing_leaves_the_queue_unread(client, auth, db, monkeypatch):
  project, chat, helper = _chat_and_helper(client, auth, db)
  _send(client, helper, SECRET, chat.id)
  run = db.get(models.ChatRun, "parent-root-earlier")
  room_run = models.ChatRun(id="room-run", root_run_id="room-run", chat_id=chat.id, status="completed",
                            provider="claude", room_project_id=project["id"])
  db.add(room_run)
  db.commit()
  carrier = agent_coordination._interrupt_peer_carrier(db, chat.id, run.id, chat=chat)
  assert SECRET in carrier["content"]
  chat.pending_messages = [
    carrier,
    {**carrier, "cid": "peer-steer:room", "content": "The header is done.", "source_work_id": "room-run"},
    {"role": "user", "content": "Go on.", "ts": 3, "cid": "typed"},
  ]
  db.commit()
  member = _share(client, auth, project["id"])
  history = str(get_writer().submit(
    PromotePending(chat_id=chat.id, run_token="next"),
  ).result(timeout=5)["history"])
  assert SECRET not in history and "header is done" in history
  db.expire_all()
  assert [row["cid"] for row in db.get(models.Chat, chat.id).pending_messages] == ["typed"]
  db.get(models.ChatRun, "next").status = "completed"
  db.commit()
  _unshare(client, auth, project["id"], member)
  _trust(client, auth, project["id"])
  assert SECRET in (await _run_turn(chat.id, monkeypatch))["user_message"]


@pytest.mark.asyncio
async def test_notes_read_just_before_sharing_are_left_out(client, auth, db, monkeypatch):
  project, chat, helper = _chat_and_helper(client, auth, db)
  _send(client, helper, SECRET, chat.id)
  read = chat_mod._read_turn_context

  def shared_after(*args):
    result = read(*args)
    assert SECRET in result.coordination.text
    _share(client, auth, project["id"])
    return result

  monkeypatch.setattr(chat_mod, "_read_turn_context", shared_after)
  call = await _run_turn(chat.id, monkeypatch)
  assert call["app_room"] is not None and "SECRET" not in call["user_message"]


@pytest.mark.asyncio
async def test_notes_read_just_before_trusting_are_read_again(client, auth, db, monkeypatch):
  project, chat, helper = _chat_and_helper(client, auth, db)
  member = _share(client, auth, project["id"])
  _send(client, helper, SECRET, chat.id)
  _from_room(client, db, project, "The header is done.", chat.id)
  _unshare(client, auth, project["id"], member)
  read = chat_mod._read_turn_context

  def trusted_after(*args):
    result = read(*args)
    assert "SECRET" not in result.coordination.text
    _trust(client, auth, project["id"])
    return result

  with monkeypatch.context() as patch:
    patch.setattr(chat_mod, "_read_turn_context", trusted_after)
    call = await _run_turn(chat.id, monkeypatch)
  assert call["app_room"] is None
  assert SECRET in call["user_message"] and "The header is done." in call["user_message"]
  after = (await _run_turn(chat.id, monkeypatch, ts=2))["user_message"]
  assert "SECRET" not in after and "header is done" not in after


def _goal_with_question(client, auth, owner_token, db):
  """A room working on a Goal whose earlier helper waits for an answer."""
  project = _project(client, auth)
  helper, _question = _asked(client, owner_token, db, "earlier")
  chat = db.get(models.Chat, helper.parent_chat_id)
  chat.project_id = project["id"]
  db.commit()
  member = _share(client, auth, project["id"])
  key, _chat, run = _room_key(db, project["id"], "edit", "ask", PACKAGES, "web", chat=chat)
  run.goal_id, run.goal_objective = "goal", "Build the site"
  persist_goal_fixture(db, run, plan={"version": 1, "tasks": [
    {"id": "header", "title": "Header", "status": "completed", "depends_on": []}]})
  helper.goal_id = helper.parent_root_run_id = "goal"
  helper.goal_task_id = "header"
  db.commit()

  def update(status=200, **body):
    response = client.post(f"/api/chats/{chat.id}/goal/update", headers=_bearer(key), json=body)
    assert response.status_code == status, response.text
    return response.json()

  return project, member, helper, update


@pytest.mark.parametrize("outcome", [
  {"complete": True}, {"cancel": "Not needed"},
  {"cannot_complete": {"reason": "No key", "efforts": "Tried", "unmet_outcome": "The site"}},
])
def test_an_earlier_helpers_question_does_not_keep_the_goal_open(
  client, auth, owner_token, db, schedules, outcome,  # noqa: F811
):
  _project_row, _member, helper, update = _goal_with_question(client, auth, owner_token, db)
  summary = update()["plan"]["summary"]
  assert summary["can_complete"] and summary["completed"] == 1
  update(**outcome)
  db.expire_all()
  assert db.get(models.ChatGoal, "goal").status != "open"
  # No one answers for a closed Goal.
  assert delegations.delegation_statuses(db, [helper]) == {helper.id: "cancelled"}


def test_an_earlier_helpers_question_outlasts_a_goal_on_hold(
  client, auth, owner_token, db, schedules,  # noqa: F811
):
  project, member, helper, update = _goal_with_question(client, auth, owner_token, db)
  update(defer="Waiting for the logo")
  db.expire_all()
  assert db.get(models.ChatGoal, "goal").status == "stopped"
  assert delegations.delegation_statuses(db, [helper]) == {helper.id: "needs_input"}


CLOSED = {"cancel": "Not needed"}


def _nested_question(client, db, helper):
  """The helper's own helper, whose question the helper has already read."""
  nested = _asking_helper(db, "nested", parent_id=helper.child_chat_id, parent_root="ask-earlier")
  nested.goal_id = "goal"
  db.commit()
  assert _ask(client, db, nested, "ask-nested").status_code == 200
  _settle(db, nested.child_chat_id, "ask-nested")
  nested.delivered_run_id = "ask-nested"
  db.commit()
  return nested


@pytest.mark.parametrize("helper_run", ["completed", "failed"])
@pytest.mark.parametrize("outcome", [
  {"complete": True}, CLOSED,
  {"cannot_complete": {"reason": "No key", "efforts": "Tried", "unmet_outcome": "The site"}},
  {"defer": "Waiting for the logo"},
])
def test_a_question_below_an_earlier_helper_does_not_keep_the_goal_open(
  client, auth, owner_token, db, schedules, outcome, helper_run,  # noqa: F811
):
  """Whether that helper waits for an answer itself or failed: no one here
  can answer either of them."""
  _project_row, _member, helper, update = _goal_with_question(client, auth, owner_token, db)
  nested = _nested_question(client, db, helper)
  db.get(models.ChatRun, "ask-earlier").status = helper_run
  db.commit()
  before = delegations.delegation_statuses(db, [helper, nested])
  assert before[nested.id] == "needs_input"
  assert update()["plan"]["summary"]["can_complete"]
  update(**outcome)
  db.expire_all()
  after = delegations.delegation_statuses(db, [helper, nested])
  if "defer" in outcome:
    assert after == before
  else:
    assert after == {helper.id: "cancelled" if helper_run == "completed" else "failed",
                     nested.id: "cancelled"}


def test_a_question_an_earlier_helper_can_still_answer_blocks(
  client, auth, owner_token, db, schedules,  # noqa: F811
):
  _project_row, _member, helper, update = _goal_with_question(client, auth, owner_token, db)
  nested = _nested_question(client, db, helper)
  # The helper has not read the question yet, so that will wake it.
  nested.delivered_run_id = None
  db.commit()
  assert EARLIER_HELPER in update(422, **CLOSED)["detail"]["message"]
  # It is working on the answer, so the nested helper's task is not done either.
  nested.delivered_run_id = "ask-nested"
  helper.goal_task_id, nested.goal_task_id = None, "header"
  db.get(models.ChatRun, "ask-earlier").status = "running"
  db.commit()
  assert update()["plan"]["summary"]["completed"] == 0
  assert EARLIER_HELPER in update(422, **CLOSED)["detail"]["message"]


def test_a_private_chat_and_a_working_helper_still_block(
  client, auth, owner_token, db, schedules,  # noqa: F811
):
  project, member, helper, update = _goal_with_question(client, auth, owner_token, db)
  # The helper's own helper is still working on the Goal.
  nested = _asking_helper(db, "nested")
  nested.parent_chat_id, nested.goal_id, nested.parent_root_run_id = helper.child_chat_id, "goal", "ask-earlier"
  db.commit()
  assert EARLIER_HELPER in update(422, complete=True)["detail"]["message"]
  db.get(models.ChatRun, "ask-nested").status = "stopped"
  _unshare(client, auth, project["id"], member)
  _trust(client, auth, project["id"])
  db.expire_all()
  run = db.query(models.ChatRun).filter_by(goal_id="goal").one()
  goal = db.get(models.ChatGoal, "goal")
  from app.goal_plans import GoalPlanError
  from app.goals import update_goal_record
  with pytest.raises(GoalPlanError, match=helper.task_key):
    update_goal_record(db, run, goal, goal.revision, complete=True)


def test_the_migration_marks_the_turns_known_to_be_in_a_room(tmp_path):
  eng = create_engine(f"sqlite:///{tmp_path / 'runs.db'}")
  _add_chat_run_room(eng)  # no runs table yet: nothing to do
  models.Base.metadata.create_all(eng)
  shared = datetime(2026, 12, 1, 9)

  def talk(db, chat_id, **start):
    db.add(create_chat(
      id=chat_id, title="c", messages=[], project_id="p",
      room_start={"access": f"p@{shared.isoformat()}", "rows": 1, **start} if start else None))
    for hour in (-1, 1, 2):
      db.add(models.ChatRun(id=f"{chat_id}{hour}", chat_id=chat_id, started_at=shared + timedelta(hours=hour)))

  with Session(eng) as db:
    db.add(models.Project(id="p", name="p", project_type="blank", root_path="p"))
    db.add(models.ProjectMember(id="sam", project_id="p", display_name="Sam", role="maintainer", joined_at=shared))
    talk(db, "shared", run="shared1")
    talk(db, "unsure", cid=None)  # placed by the 0144 migration, without its run
    talk(db, "earlier-share", run="earlier-share-1", access="p@2026-11-01T09:00:00")
    talk(db, "no-room")
    talk(db, "sams")
    db.add(models.ProjectGuestChat(chat_id="sams", member_id="sam"))
    db.commit()
  with eng.begin() as conn:
    conn.execute(text("ALTER TABLE chat_runs DROP COLUMN room_project_id"))
  _add_chat_run_room(eng)
  _add_chat_run_room(eng)
  with Session(eng) as db:
    assert {run.id for run in db.query(models.ChatRun).filter_by(room_project_id="p")} == {
      "shared1", "shared2", "sams-1", "sams1", "sams2"}
  eng.dispose()
