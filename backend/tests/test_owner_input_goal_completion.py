"""Which open owner requests hold a Goal's completion, and what completion
does to the claim of an approval the chat still asks."""
import pytest

from app import models, owner_input_requests as requests
from app.database import SessionLocal
from tests import owner_input_fixtures as inputs
from tests.test_goal_plans import _active_goal, _agent_run_auth, _update


TASKS = [{"id": "build", "title": "Build"}, {"id": "deploy", "title": "Deploy"}]
OFFER = {"prompt": "Contribute this fix upstream too?"}


def _planned_goal(client, owner_token, db):
  _auth, chat_id = _active_goal(client, owner_token, db)
  assert _update(client, db, chat_id, {"tasks": TASKS}).status_code == 200
  return chat_id


def _finish_tasks(client, db, chat_id):
  finished = _update(client, db, chat_id, {"tasks": [
    {"id": task["id"], "status": "completed"} for task in TASKS]})
  assert finished.status_code == 200, finished.text


def _goal_status(goal_id="goal-1"):
  with SessionLocal() as session:
    return session.get(models.ChatGoal, goal_id).status


@pytest.mark.parametrize("goal_id, blocks", [
  pytest.param("goal-1", None, id="offer-without-blocks"),
  pytest.param("goal-1", {"work": "Opening the upstream pull request"}, id="work-only"),
  pytest.param("goal-other", {"tasks": ["other-task"]}, id="another-goals"),
  pytest.param(None, {"tasks": ["unrelated"]}, id="no-goal"),
])
def test_an_offer_left_open_does_not_hold_a_finished_goal(
  client, owner_token, db, goal_id, blocks,
):
  chat_id = _planned_goal(client, owner_token, db)
  _finish_tasks(client, db, chat_id)
  requests.record_request(db, chat_id=chat_id, run_id="goal-root", goal_id=goal_id,
                       key="contribute-upstream", spec=OFFER, blocks=blocks)

  completed = _update(client, db, chat_id, {"complete": True})

  assert completed.status_code == 200, completed.text
  assert _goal_status() == "completed"
  with SessionLocal() as session:
    assert [row.key for row in requests.open_requests(session, chat_id)] == [
      "contribute-upstream"]


def test_another_goals_request_never_fences_a_task_sharing_its_id(client, owner_token, db):
  chat_id = _planned_goal(client, owner_token, db)
  requests.record_request(db, chat_id=chat_id, run_id="goal-root", goal_id="goal-earlier",
                       key="earlier-deploy", spec={"prompt": "Deploy the old build?"},
                       blocks={"tasks": ["deploy"]})

  finished = _update(client, db, chat_id, {"tasks": [{"id": "deploy", "status": "completed"}]})

  assert finished.status_code == 200, finished.text


def test_this_goals_request_fences_its_task(client, owner_token, db):
  chat_id = _planned_goal(client, owner_token, db)
  requests.record_request(db, chat_id=chat_id, run_id="goal-root", goal_id="goal-1",
                       key="release-target", spec={"prompt": "Staging or production?"},
                       blocks={"tasks": ["deploy"]})

  refused = _update(client, db, chat_id, {"tasks": [{"id": "deploy", "status": "completed"}]})

  assert refused.status_code != 200 and "release-target" in refused.text


def test_a_request_fencing_this_goals_task_holds_its_completion(client, owner_token, db):
  chat_id = _planned_goal(client, owner_token, db)
  _finish_tasks(client, db, chat_id)
  requests.record_request(db, chat_id=chat_id, run_id="goal-root", goal_id="goal-1",
                       key="release-target", spec={"prompt": "Staging or production?"},
                       blocks={"tasks": ["deploy"]})

  refused = _update(client, db, chat_id, {"complete": True})

  assert refused.status_code == 422 and "release-target" in refused.text, refused.text
  assert _goal_status() == "open"


def test_a_goal_task_a_request_names_must_exist_in_the_plan(client, owner_token, db):
  chat_id = _planned_goal(client, owner_token, db)
  agent = _agent_run_auth(db, chat_id, "goal-root")

  refused = inputs.add(client, chat_id, agent, "publish", **inputs.APPROVAL,
                       blocks={"tasks": ["deploy-prod"]})
  recorded = inputs.add(client, chat_id, agent, "tone", prompt="Casual or formal?",
                        blocks={"tasks": ["deploy"]})
  revised = inputs.edit(client, chat_id, agent, op="update", key="tone",
                        blocks={"tasks": ["ship"]})

  assert refused.status_code == 422, refused.text
  assert "deploy-prod" in refused.text and "build, deploy" in refused.text
  # Refused before anything was claimed.
  with SessionLocal() as session:
    assert session.query(models.AgentWorkClaim).count() == 0
  assert recorded.status_code == 200, recorded.text
  assert revised.status_code == 422 and "ship" in revised.text


def test_an_approval_still_asked_keeps_its_claim_past_goal_completion(client, owner_token, db):
  chat_id = _planned_goal(client, owner_token, db)
  agent = _agent_run_auth(db, chat_id, "goal-root")
  offered = inputs.add(client, chat_id, agent, "publish", **inputs.APPROVAL)
  assert offered.status_code == 200, offered.text
  work_key = inputs.APPROVAL["work_key"]
  with SessionLocal() as session:
    assert session.query(models.AgentWorkClaim).filter_by(
      work_key=work_key).one().owner_goal_id == "goal-1"
  _finish_tasks(client, db, chat_id)

  completed = _update(client, db, chat_id, {"complete": True})

  assert completed.status_code == 200, completed.text
  from app.agent_work_claims import stage_settle_claims_with_owner

  with SessionLocal() as session:
    # The repair pass after a Goal ends leaves the detached claim alone too.
    stage_settle_claims_with_owner(session, chat_id)
    session.commit()
    claim = session.query(models.AgentWorkClaim).filter_by(work_key=work_key).one()
    assert (claim.owner_chat_id, claim.owner_goal_id) == (chat_id, None)
    assert claim.released_at is None and claim.completed_at is None

  # Withdrawing the approval later releases it.
  with SessionLocal() as session:
    _row, released = requests.withdraw(session, chat_id=chat_id, ref="publish",
                                       reason="The owner chose not to publish.")
  assert released is True
  with SessionLocal() as session:
    assert session.query(models.AgentWorkClaim).filter_by(
      work_key=work_key).one().released_at is not None


def test_a_goal_ended_unfinished_withdraws_the_approval_whose_claim_it_releases(
  client, owner_token, db,
):
  chat_id = _planned_goal(client, owner_token, db)
  agent = _agent_run_auth(db, chat_id, "goal-root")
  assert inputs.add(client, chat_id, agent, "publish", **inputs.APPROVAL).status_code == 200

  assert _update(client, db, chat_id, {"tasks": [
    {"id": task["id"], "status": "cancelled", "result": "Called off."} for task in TASKS]}).status_code == 200
  cancelled = _update(client, db, chat_id, {"cancel": "The release was called off."})

  assert cancelled.status_code == 200, cancelled.text
  with SessionLocal() as session:
    claim = session.query(models.AgentWorkClaim).filter_by(
      work_key=inputs.APPROVAL["work_key"]).one()
    assert claim.released_at is not None
    # The owner is never offered an action nobody holds any more.
    assert requests.open_requests(session, chat_id) == []
    settled = requests.settled_since_last_turn(session, chat_id)
  assert [(row["key"], row["status"], row["settled_by"]) for row in settled] == [
    ("publish", "withdrawn", "platform")]
  assert "cancelled" in settled[0]["reason"]


def test_an_approval_named_as_finished_completes_with_its_goal(client, owner_token, db):
  chat_id = _planned_goal(client, owner_token, db)
  agent = _agent_run_auth(db, chat_id, "goal-root")
  inputs.add(client, chat_id, agent, "publish", **inputs.APPROVAL)
  _finish_tasks(client, db, chat_id)
  finish = {"complete": True, "finished_claims": [inputs.APPROVAL["work_key"]]}

  # Not done while the owner has not chosen.
  refused = _update(client, db, chat_id, finish)
  assert refused.status_code == 422 and "still open" in refused.text, refused.text
  with SessionLocal() as session:
    row = requests.open_request_by_key(session, chat_id, "publish")
    row.status, row.answered_by, row.answer_json = "answered", "card", {
      "text": "Publish", "selected": ["0"]}
    session.commit()
  completed = _update(client, db, chat_id, finish)

  assert completed.status_code == 200, completed.text
  with SessionLocal() as session:
    claim = session.query(models.AgentWorkClaim).filter_by(
      work_key=inputs.APPROVAL["work_key"]).one()
    assert claim.completed_at is not None


def test_a_request_recorded_while_the_goal_was_stopped_fences_it_once_resumed(
  client, owner_token, db,
):
  chat_id = _planned_goal(client, owner_token, db)
  _finish_tasks(client, db, chat_id)
  with SessionLocal() as session:
    session.get(models.ChatGoal, "goal-1").status = "stopped"
    session.commit()
  # Recorded by a turn with no Goal attached.
  requests.record_request(db, chat_id=chat_id, run_id=None, goal_id=None,
                       key="release-target", spec={"prompt": "Staging or production?"},
                       blocks={"tasks": ["deploy"]})
  # One that names none of the Goal's tasks is not the Goal's to wait on.
  requests.record_request(db, chat_id=chat_id, run_id=None, goal_id=None,
                       key="tone", spec={"prompt": "How formal?"})

  assert inputs.start_turn(chat_id, "resume-run", "continue")
  assert inputs.request_row("tone").goal_id is None
  refused = _update(client, db, chat_id, {"complete": True}, run_id="resume-run")

  assert refused.status_code == 422 and "release-target" in refused.text, refused.text
  assert inputs.request_row("release-target").goal_id == "goal-1"
  with SessionLocal() as session:
    requests.withdraw(session, chat_id=chat_id, ref="release-target", reason="Moot.")
  completed = _update(client, db, chat_id, {"complete": True}, run_id="resume-run")
  assert completed.status_code == 200, completed.text


def test_a_request_recorded_before_mid_turn_promotion_belongs_to_the_promoted_goal(chat, db):
  from app.chat_writer import PromoteRunToGoal, get_writer

  run = models.ChatRun(id="ordinary", root_run_id="ordinary", chat_id=chat.id, status="running")
  db.add(run)
  db.commit()
  requests.record_request(db, chat_id=chat.id, run_id=run.id, goal_id=None,
                       key="release-target", spec={"prompt": "Staging or production?"},
                       blocks={"tasks": ["deploy"]})
  # Asked by an earlier plain turn: not this attempt's, so not the Goal's.
  requests.record_request(db, chat_id=chat.id, run_id="earlier", goal_id=None,
                       key="tone", spec={"prompt": "How formal?"})

  promoted = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship the release"))

  assert inputs.request_row("release-target").goal_id == promoted["goal_id"]
  assert inputs.request_row("tone").goal_id is None
  with SessionLocal() as session:
    goal = session.get(models.ChatGoal, promoted["goal_id"])
    goal.plan_json = {"tasks": TASKS}
    session.commit()
    with pytest.raises(requests.RequestError, match="release-target"):
      requests.require_tasks_not_waiting_on_owner(session, goal, [], completing=True)


def test_a_goal_less_turn_naming_a_goals_tasks_asks_for_that_goal(chat, db):
  for goal_id, tasks in (("goal-a", ["build", "deploy"]), ("goal-b", ["deploy", "ship"])):
    db.add(models.ChatGoal(id=goal_id, chat_id=chat.id, objective=goal_id, status="stopped",
                           plan_json={"tasks": [{"id": task, "title": task} for task in tasks]}))
  db.commit()

  requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None,
                          key="own", spec={"prompt": "About the build?"}, blocks={"tasks": ["build"]})
  # A task id two Goals share would be a guess: refused, nothing recorded.
  # Ids two Goals share, or ids spread across Goals, would be a guess:
  # refused, nothing recorded.
  for key, tasks in (("shared", ["deploy"]), ("spread", ["build", "ship"])):
    with pytest.raises(requests.RequestError, match="exactly one"):
      requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None,
                              key=key, spec={"prompt": f"About {key}?"},
                              blocks={"tasks": tasks})
    assert requests.open_request_by_key(db, chat.id, key) is None
  assert inputs.request_row("own").goal_id == "goal-a"

  # An update that first names a Goal's task hands the request to that Goal
  # the same way, and is refused for an ambiguous id.
  requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None,
                          key="later", spec={"prompt": "About the later step?"})
  with pytest.raises(requests.RequestError, match="exactly one"):
    requests.revise_request(db, chat_id=chat.id, ref="later", spec=None,
                            blocks={"tasks": ["deploy"]}, goal_id=None)
  assert inputs.request_row("later").goal_id is None
  requests.revise_request(db, chat_id=chat.id, ref="later", spec=None,
                          blocks={"tasks": ["ship"]}, goal_id=None)
  assert inputs.request_row("later").goal_id == "goal-b"
