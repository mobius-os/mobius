"""A shared project's agent works on its chat's Goal, but reads back only the
texts it wrote itself: an agent with the owner's whole reach may have written
the others before the project was shared."""

import json
import re

import pytest
from sqlalchemy import create_engine, inspect, text

from app import models
from app.goals import FROM_BEFORE, resume_context, update_goal_record
from app.goal_plans import EARLIER_HELPER, serialize_goal
from tests.goal_fixtures import persist_goal_fixture
from tests.test_delegations import _seed_delegation
from tests.test_goal_distributed_scenarios import (  # noqa: F401 (started is a fixture)
  _brief, _goal_parent, _helper_headers, _helper_run, _spawned, started,
)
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

  def update(status=200, **body):
    response = client.post(
      f"/api/chats/{chat.id}/goal/update", headers={"Authorization": f"Bearer {key}"}, json=body,
    )
    assert response.status_code == status, response.text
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


def test_a_text_someone_else_writes_over_is_no_longer_the_rooms_to_read(client, auth, db):
  _project_row, _member, chat, run, update = _room(client, auth, db)
  goal = _goal(db, chat, run)
  update(next_action="Test it", tasks=[{"id": "old", "note": "Header done", "result": "Ready"}])
  # A helper from before sharing, and a turn of the owner's own agent that has
  # not been stopped yet, still write with the owner's whole reach.
  helper = models.ChatRun(id="helper-run", chat_id="helper-chat", status="running", provider="claude")
  db.expire_all()
  update_goal_record(db, helper, goal, goal.revision, tasks=[{"id": "old", "note": "SECRET late"}])
  update_goal_record(db, run, goal, goal.revision, next_action="SECRET next",
                     tasks=[{"id": "extra", "title": "SECRET step"}])
  seen = json.dumps(update()) + resume_context(db, run.id)
  assert "SECRET" not in seen and "Header done" not in seen and "Test it" not in seen
  assert "Ready" in seen
  assert "SECRET" not in json.dumps(update(tasks=[{"id": "extra", "status": "completed"}]))


def test_a_room_sees_that_a_text_is_private_and_cannot_blank_it_by_accident(client, auth, db):
  _project_row, _member, chat, run, update = _room(client, auth, db)
  goal = _goal(db, chat, run)
  goal.plan_json = {**goal.plan_json, "tasks": [
    *goal.plan_json["tasks"],
    {"id": "next", "title": "SECRET next", "note": SECRET, "result": SECRET,
     "status": "pending", "depends_on": []},
  ]}
  db.commit()
  brief = resume_context(db, run.id)
  assert '"has_note":true' in brief and '"has_result":true' in brief
  [step, _next] = update()["plan"]["tasks"]
  assert {step[key] for key in ("title", "note", "result", "completion_condition")} == {FROM_BEFORE}
  after = update(next_action=FROM_BEFORE, tasks=[
    {**{key: step[key] for key in ("id", "title", "note", "result")}, "status": "completed"}])
  assert after["plan"]["tasks"][0]["status"] == "completed"
  db.expire_all()
  saved = goal.plan_json["tasks"][0]
  assert saved["title"] == saved["note"] == saved["result"] == goal.next_action == SECRET


def test_an_earlier_helper_keeps_its_assignment_and_nobody_saves_a_placeholder(
  client, auth, owner_token, db, started,
):
  project = _project(client, auth)
  chat_id = _goal_parent(client, owner_token, db)
  db.get(models.Chat, chat_id).project_id = project["id"]
  goal = db.get(models.ChatGoal, "release-goal")
  goal.plan_json = {**goal.plan_json, "tasks": [
    {**task, "note": SECRET} for task in goal.plan_json["tasks"]]}
  goal.next_action = SECRET
  db.commit()
  helper = _spawned(client, owner_token, db, chat_id, "builder", "backend")
  run_id = _helper_run(db, helper, "builder-run")
  before = _brief(client, db, helper, run_id)["goal"]
  _share(client, auth, project["id"])
  assert _brief(client, db, helper, run_id)["goal"] == before
  assert FROM_BEFORE not in json.dumps(before) and SECRET in json.dumps(before)

  # What sharing hides, the owner's own agent may still send back as shown.
  db.expire_all()
  saved = goal.plan_json["tasks"]
  passed_back = [{"id": "backend-api", "title": FROM_BEFORE, "note": FROM_BEFORE}]
  sent = client.post(f"/api/chats/{helper.child_chat_id}/goal/tasks", json={"tasks": passed_back},
                     headers=_helper_headers(db, helper, run_id))
  assert sent.status_code == 200, sent.text
  db.expire_all()
  update_goal_record(db, db.get(models.ChatRun, "coord-run"), goal, goal.revision,
                     tasks=passed_back, next_action=FROM_BEFORE)
  db.expire_all()
  assert goal.plan_json["tasks"] == saved and goal.next_action == SECRET


def test_refusals_name_no_earlier_helper_or_claim(client, auth, db):
  project, _member, chat, run, update = _room(client, auth, db)
  _goal(db, chat, run)
  _parent, _child, helper = _seed_delegation(
    db, suffix="secret", parent_id=chat.id, child_status="running",
  )
  row = db.get(models.Delegation, helper)
  row.app_id, row.goal_id, row.parent_root_run_id = None, "goal", "goal"
  owner = db.query(models.Owner).first()
  for id, key in (("c", "secret:deploy"), ("own", f"project:{project['id']}:build")):
    db.add(models.AgentWorkClaim(
      id=id, acquisition_id=id, owner_id=owner.id, owner_chat_id=chat.id,
      owner_run_id=run.id, owner_goal_id="goal", work_key=key, summary=SECRET,
    ))
  db.commit()

  assert update()["plan"]["summary"]["completion_blockers"] == ["old", EARLIER_HELPER]
  done = [{"id": "old", "status": "completed"}]
  for body in ({"complete": True, "tasks": done}, {"defer": "Later"}):
    refused = update(422, **body)
    assert EARLIER_HELPER in refused["detail"]["message"]
    assert "secret" not in json.dumps(refused) and helper not in json.dumps(refused)
  # People still see which helper it is.
  assert "task-secret" in json.dumps(serialize_goal(db, run, db.get(models.ChatGoal, "goal")))

  db.query(models.ChatRun).filter_by(id="child-run-secret").one().status = "cancelled"
  db.commit()
  refused = update(422, complete=True, tasks=done, finished_claims=["mistyped"])
  assert f"project:{project['id']}:build" in refused["detail"]["message"]
  assert "secret" not in json.dumps(refused)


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
