"""A shared project's agent works on its chat's Goal, but reads back only the
texts it wrote itself: an agent with the owner's whole reach may have written
the others before the project was shared."""

import json
import re

import pytest
from sqlalchemy import create_engine, inspect, text

from app import models
from app.goals import resume_context, update_goal_record
from app.goal_plans import serialize_goal
from tests.goal_fixtures import persist_goal_fixture
from tests.test_delegations import _seed_delegation
from tests.test_project_agent_access import (
  PACKAGES, _project, _room_key, _run_turn, _share, _trust, _unshare,
)

SECRET = "SECRET from the owner's other files"


def _goal(db, chat, run, **fields):
  run.goal_id, run.goal_objective = "goal", "Build the site"
  goal = persist_goal_fixture(db, run, plan={"version": 1, "tasks": [
    {"id": "old", "title": SECRET, "note": SECRET, "result": SECRET,
     "completion_condition": SECRET, "status": "running", "depends_on": []},
  ]}, revision=3)
  goal.next_action = goal.checkpoint = SECRET
  for key, value in fields.items():
    setattr(goal, key, value)
  db.commit()
  return goal


def _room(client, auth, db):
  project = _project(client, auth)
  member = _share(client, auth, project["id"])
  key, chat, run = _room_key(db, project["id"], "edit", "ask", PACKAGES, "web")

  def update(**body):
    response = client.post(
      f"/api/chats/{chat.id}/goal/update", headers={"Authorization": f"Bearer {key}"}, json=body,
    )
    assert response.status_code == 200, response.text
    return response.json()

  return project, member, chat, run, update


def test_a_room_reads_back_only_its_own_goal_texts(client, auth, db):
  _project_row, _member, chat, run, update = _room(client, auth, db)
  goal = _goal(db, chat, run)
  # Goal-less helpers and claims of the owner's own agent are named nowhere.
  _parent, _child, helper = _seed_delegation(
    db, suffix="earlier", parent_id=chat.id, child_status="running",
  )
  db.get(models.Delegation, helper).app_id = None
  owner = db.query(models.Owner).first()
  db.add(models.AgentWorkClaim(
    id="c", acquisition_id="a", owner_id=owner.id, owner_chat_id=chat.id,
    owner_run_id=run.id, owner_goal_id="goal", work_key="secret:deploy", summary=SECRET,
  ))
  db.commit()

  seen = update()
  for private in ("SECRET", "secret:deploy", helper, "task-earlier"):
    assert private not in json.dumps(seen) + resume_context(db, run.id)
  assert seen["goal"]["objective"] == "Build the site"
  [step] = seen["plan"]["tasks"]
  assert (step["id"], step["status"]) == ("old", "running")
  assert "Build the site" in resume_context(db, run.id)

  after = update(next_action="Test it", tasks=[
    {"id": "old", "status": "completed", "result": "Header done"},
    {"id": "new", "title": "Footer", "note": "Ask for colours", "status": "running"},
  ])
  assert "SECRET" not in json.dumps(after)
  again = json.dumps(update()) + resume_context(db, run.id)
  for own in ("Test it", "Header done", "Footer", "Ask for colours"):
    assert own in again
  assert "SECRET" not in again
  # Saved and shown to people as before.
  db.expire_all()
  saved = {task["id"]: task for task in goal.plan_json["tasks"]}
  assert saved["old"]["title"] == saved["old"]["note"] == SECRET
  assert SECRET in json.dumps(serialize_goal(db, run, goal))
  assert update(tasks=[{"id": "new", "status": "completed"}])
  assert update(complete=True)["goal"]["status"] == "completed"


def test_a_goal_an_earlier_agent_closed_or_deferred_keeps_its_reason(client, auth, db):
  _project_row, _member, chat, run, update = _room(client, auth, db)
  goal = _goal(db, chat, run, status="cancelled", result=SECRET)
  assert "SECRET" not in json.dumps(update())
  goal.status = "stopped"
  goal.hold_json = {"cause": "deferred", "actor": "agent", "source_id": "r", "run_id": "r",
                    "actor_id": "r", "at": "2026-12-25T10:00:00+00:00", "reason": SECRET}
  db.commit()
  held = update()
  assert held["goal"]["hold"]["cause"] == "deferred" and "SECRET" not in json.dumps(held)


def test_a_room_reads_the_reason_it_deferred_for(client, auth, db):
  _project_row, _member, chat, run, update = _room(client, auth, db)
  _goal(db, chat, run)
  assert update(defer="Waiting for the logo")["goal"]["hold"]["reason"] == "Waiting for the logo"
  assert update()["goal"]["hold"]["reason"] == "Waiting for the logo"


def test_a_helpers_late_note_stays_hidden_and_a_new_share_starts_over(client, auth, db):
  project, member, chat, run, update = _room(client, auth, db)
  goal = _goal(db, chat, run)
  helper = models.ChatRun(id="helper-run", chat_id="helper-chat", status="running", provider="claude")
  update_goal_record(db, helper, goal, goal.revision, tasks=[{"id": "old", "note": "SECRET late"}])
  assert "SECRET" not in json.dumps(update())
  update(tasks=[{"id": "old", "note": "From the first share"}])
  _unshare(client, auth, project["id"], member)
  _trust(client, auth, project["id"])
  db.expire_all()
  assert SECRET in resume_context(db, run.id)
  _share(client, auth, project["id"])
  db.expire_all()
  seen = resume_context(db, run.id)
  assert "SECRET" not in seen and "From the first share" not in seen


@pytest.mark.asyncio
async def test_continuing_an_earlier_goal_in_a_shared_project_gives_no_notes(client, auth, db, monkeypatch):
  _project_row, _member, chat, run, _update = _room(client, auth, db)
  run.status = "completed"
  chat.pending_messages = [{"role": "user", "content": "continue", "ts": 1, "cid": "go-on"}]
  _goal(db, chat, run)
  call = await _run_turn(chat.id, monkeypatch, queued=True)
  brief = re.search(r"<mobius_goal>.*</mobius_goal>", call["user_message"], re.S)[0]
  assert "Build the site" in brief and "SECRET" not in call["user_message"]


def test_the_migration_marks_no_existing_text(tmp_path):
  from app.schema_migrations import _add_goal_room_texts
  eng = create_engine(f"sqlite:///{tmp_path / 'goals.db'}")
  _add_goal_room_texts(eng)  # no Goal table yet: nothing to do
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE chat_goals (id VARCHAR(64) PRIMARY KEY)"))
    conn.execute(text("INSERT INTO chat_goals (id) VALUES ('g')"))
  _add_goal_room_texts(eng)
  _add_goal_room_texts(eng)
  assert "room_texts" in {column["name"] for column in inspect(eng).get_columns("chat_goals")}
  with eng.connect() as conn:
    assert conn.execute(text("SELECT room_texts FROM chat_goals")).scalar() is None
  eng.dispose()
