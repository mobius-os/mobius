"""Who a question in a shared chat is for.

An agent's question is for anyone in the chat unless it names one person
(`for`): the owner or one guest. Everyone is served it with that name; only
that person's answer is taken, a question for a guest never asks for the
owner's attention, and it closes when that guest's access ends
(``owner_input_requests``, "Who a question in a shared chat is for").
"""
from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import event

from app import chat_shares, models, owner_input_requests as requests, transcript_rows
from app.database import SessionLocal
from app.routes import chats_stream
from tests.owner_input_fixtures import (  # noqa: F401
  APPROVAL, QUESTION, answer, asking_run_id, complete_turn, edit, entry, item, no_wake, request_row, run_auth, shown, start_run,
)
from tests.test_shared_chat_guests import _directory, _invite, _join, _open, _secret, guest  # noqa: F401


@pytest.fixture
def bob(client, auth, chat, guest):  # noqa: F811
  """A second guest, joined after @alice."""
  invited = _invite(client, auth, chat.id, handle="bob")
  joined = _join(client, _secret(invited), key="b" * 32)
  _session, headers = _open(client, joined.json()["pass"], instance="guest-instance-0002")
  return {"headers": headers, "member": invited["invited"]}


@pytest.fixture
def ask(client, chat, run_auth, no_wake, monkeypatch):  # noqa: F811
  """Record questions as the chat's agent and show them, as a turn end does."""
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)

  def add(key, **body):
    response = edit(client, chat.id, run_auth, op="add", key=key, **{**QUESTION, **body})
    if response.status_code == 200:
      with SessionLocal() as session:
        row = session.query(models.OwnerInputRequest).filter_by(key=key, status="open").one()
        row.shown_revision = row.revision
        session.commit()
    return response
  return add


def _settled(chat_id, key):
  with SessionLocal() as session:
    return next(row for row in requests.settled_since_last_turn(session, chat_id) if row["key"] == key)


def _needs_owner(chat_id):
  with SessionLocal() as session:
    return requests.needs_owner(session, chat_id)


def test_only_the_named_guest_answers_and_the_agent_hears_who_did(client, auth, chat, guest, bob, ask):  # noqa: F811
  assert ask("tone", **{"for": "@Alice"}).status_code == 200
  for headers in (auth, bob["headers"]):
    refused = answer(client, headers, chat.id, item("tone", text="Casual"))
    assert refused.status_code == 409, refused.text
    assert "@alice" in refused.text
    assert request_row("tone").status == "open"
  taken = answer(client, guest["headers"], chat.id, item("tone", text="Formal"))
  assert taken.status_code == 202, taken.text
  assert _settled(chat.id, "tone")["settled_by"] == "@alice (guest)"
  assert _settled(chat.id, "tone")["answer"] == {"text": "Formal"}


@pytest.mark.parametrize("name", ["owner", "@olivia"])
def test_only_the_owner_answers_a_question_for_the_owner(client, auth, chat, guest, ask, name):  # noqa: F811
  assert ask("budget", **{"for": name}).json()["open"][0]["for"] == "owner"
  assert answer(client, guest["headers"], chat.id, item("budget", text="Plenty")).status_code == 409
  assert request_row("budget").status == "open"
  assert answer(client, auth, chat.id, item("budget", text="None")).status_code == 202
  assert _settled(chat.id, "budget")["settled_by"] == "owner"


def test_one_refused_answer_sends_none_of_them(client, chat, guest, ask):  # noqa: F811
  ask("tone")
  ask("budget", prompt="What may it cost?", **{"for": "owner"})
  both = answer(client, guest["headers"], chat.id, item("tone", text="Formal"), item("budget", text="Plenty"))
  assert both.status_code == 409
  assert {request_row(key).status for key in ("tone", "budget")} == {"open"}


def test_everyone_is_served_who_a_question_is_for_and_no_member_ids(client, auth, chat, guest, ask):  # noqa: F811
  ask("tone", **{"for": "@alice"})
  ask("size", prompt="How long should it be?")
  for headers in (auth, guest["headers"]):
    served = client.get(f"/api/chats/{chat.id}", headers=headers)
    view = served.json()["owner_requests"]
    assert entry(view, "tone")["for"] == {"role": "guest", "handle": "@alice"}
    assert entry(view, "size")["for"] == {"role": "anyone"}
    assert guest["member"] not in str(view)


def test_an_answer_keeps_who_was_asked(client, chat, db, guest, ask):  # noqa: F811
  ask("tone", **{"for": "@alice"})
  answer(client, guest["headers"], chat.id, item("tone", text="Formal"))
  db.expire_all()
  row = next(row for row in db.get(models.Chat, chat.id).pending_messages if row.get("owner_answers"))
  assert row["owner_answers"][0]["asked"]["for"] == {"role": "guest", "handle": "@alice"}
  assert row["owner_answers"][0]["author"] == "@alice"


def test_a_question_for_a_guest_does_not_ask_for_the_owner(chat, guest, ask):  # noqa: F811
  ask("tone", **{"for": "@alice"})
  assert not _needs_owner(chat.id)
  assert not requests.requests_need_owner(shown(chat.id))
  ask("size", prompt="How long should it be?")
  assert _needs_owner(chat.id)
  assert requests.requests_need_owner(shown(chat.id))


def test_the_owner_is_pushed_only_what_they_may_answer(client, chat, guest, run_auth, monkeypatch):  # noqa: F811
  from app import owner_input
  pushed = []

  async def notify(_chat_id, items):
    pushed.extend(entry["prompt"] for entry in items)

  monkeypatch.setattr(owner_input, "notify_owner_requests", notify)
  edit(client, chat.id, run_auth, op="add", key="tone", **QUESTION, **{"for": "@alice"})
  edit(client, chat.id, run_auth, op="add", key="size", prompt="How long should it be?")
  asyncio.run(complete_turn(chat.id, monkeypatch, asking_run_id(chat), side_tasks=True))
  assert pushed == ["How long should it be?"]
  assert {row["key"] for row in shown(chat.id)} == {"tone", "size"}


@pytest.mark.parametrize("leaves, reason", [
  (chat_shares.leave, "@alice left this chat"),
  (chat_shares.remove, "@alice no longer has access to this chat"),
])
def test_a_question_closes_when_the_only_person_who_could_answer_goes(chat, db, guest, bob, ask, leaves, reason):  # noqa: F811
  ask("tone", **{"for": "@alice"})
  ask("size", prompt="How long should it be?", **{"for": "@bob"})
  ask("place", prompt="Where does it go?")
  leaves(db, db.get(models.ChatShareMember, guest["member"]))
  assert {row["key"] for row in shown(chat.id)} == {"size", "place"}
  settled = _settled(chat.id, "tone")
  assert (settled["status"], settled["settled_by"], settled["reason"]) == ("withdrawn", "platform", reason)


def test_the_agent_can_ask_someone_else_or_everyone(client, auth, chat, guest, run_auth, ask):  # noqa: F811
  ask("tone", **{"for": "@alice"})
  stale = item("tone", text="Formal")
  # Rewording keeps who it is for.
  edit(client, chat.id, run_auth, op="update", key="tone", prompt="Formal or casual?")
  assert entry(shown(chat.id), "tone")["for"]["handle"] == "@alice"
  opened = edit(client, chat.id, run_auth, op="update", key="tone", **{"for": "anyone"})
  assert opened.json()["result"] == "revised"
  assert entry(shown(chat.id), "tone")["for"] == {"role": "anyone"}
  assert answer(client, guest["headers"], chat.id, stale).status_code == 409
  assert answer(client, auth, chat.id, item("tone", text="Casual")).status_code == 202


def test_two_people_can_be_asked_the_same_question(chat, guest, bob, ask):  # noqa: F811
  assert ask("zone-a", **{"for": "@alice"}).status_code == 200
  assert ask("zone-b", **{"for": "@bob"}).status_code == 200
  again = ask("zone-c", **{"for": "@bob"})
  assert again.status_code == 422 and "zone-b" in again.text


@pytest.mark.parametrize("name, says", [
  ("@carol", "@alice"), ("alice", "@handle"), ("@", "@handle"), ("everyone", "@handle"),
])
def test_a_question_names_only_someone_in_the_chat(chat, guest, ask, name, says):  # noqa: F811
  refused = ask("tone", **{"for": name})
  assert refused.status_code == 422 and says in refused.text


def test_approvals_and_ordinary_chats_name_nobody(client, chat, db, run_auth):  # noqa: F811
  alone = edit(client, chat.id, run_auth, op="add", key="tone", **QUESTION, **{"for": "owner"})
  assert alone.status_code == 422 and "shared" in alone.text
  approval = edit(client, chat.id, run_auth, op="add", key="publish", **{**APPROVAL, "work_key": f"x:{uuid.uuid4()}"},
                  **{"for": "owner"})
  assert approval.status_code == 422 and "does not take for" in approval.text
  edit(client, chat.id, run_auth, op="add", key="size", prompt="How long should it be?")
  row = db.query(models.OwnerInputRequest).filter_by(key="size").one()
  row.shown_revision = row.revision
  db.commit()
  assert "for" not in shown(chat.id)[0]


# -- When the only person who could answer is gone ----------------------------


@pytest.fixture
def waiting(chat, db, monkeypatch):
  """End the chat's turn with a Goal that waits on what ``questions`` ask."""
  def end_turn(*questions, goal_status="open"):
    chat_id = chat.id
    start_run(db, chat_id, "goal-run", "Finish the page")
    run = db.get(models.ChatRun, "goal-run")
    run.goal_id, run.goal_objective, run.provider_execution_admitted = "goal-page", "Finish the page", True
    goal = models.ChatGoal(id="goal-page", chat_id=chat_id, objective="Finish the page", status="open", revision=1,
                           plan_json={"version": 1, "tasks": []})
    db.add(goal)
    db.commit()
    for key, person in questions:
      requests.record_request(db, chat_id=chat_id, run_id="goal-run", goal_id="goal-page", key=key,
                              spec={"prompt": f"What about the {key}?", "for": person})
    asyncio.run(complete_turn(chat_id, monkeypatch, "goal-run", "Over to you."))
    with SessionLocal() as session:
      session.get(models.ChatGoal, "goal-page").status = goal_status
      session.commit()
    db.expire_all()
    return chat_id
  return end_turn


@pytest.fixture
def started(monkeypatch):
  """The turns started from here on, none of which runs a provider."""
  from app import chat_start
  turns = []

  def spawn(turn, *, chat_id):
    turn.close()
    turns.append(chat_id)
    chat_start.discard_starting(chat_id)

  monkeypatch.setattr(chat_start, "spawn_chat_turn", spawn)
  return turns


def _handoff(chat_id):
  from app.goal_plans import presented_goal
  with SessionLocal() as session:
    return presented_goal(session, chat_id)["handoff"]


def _goes(client, auth, chat_id, guest, how):  # noqa: F811
  if how == "leaves":
    done = client.post("/api/chat-guests/leave", headers={"Authorization": f"Bearer {guest['pass']}"})
  else:
    done = client.delete(f"/api/chat-shares/{chat_id}/people/{guest['member']}", headers=auth)
  assert done.status_code in (200, 204), done.text


ALICE = {"role": "guest", "handle": "@alice"}
WAITING = {"kind": "owner_input", "reason": "saved_card"}


def test_a_goal_says_whose_answer_it_waits_for(client, auth, guest, bob, waiting):  # noqa: F811
  chat_id = waiting(("tone", "@alice"), ("place", "@bob"), ("size", "anyone"))
  # The owner may answer one of them.
  assert _handoff(chat_id) == WAITING
  assert answer(client, guest["headers"], chat_id, item("size", text="Short")).status_code == 202
  # Without member ids, and the Goal still waits.
  assert _handoff(chat_id) == {**WAITING, "waiting_for": [ALICE, {"role": "guest", "handle": "@bob"}]}
  assert guest["member"] not in str(_handoff(chat_id))


def test_muting_quiets_the_owners_own_questions_only(client, auth, guest, waiting):  # noqa: F811
  chat_id = waiting(("tone", "@alice"), ("budget", "owner"))
  assert _handoff(chat_id) == {**WAITING, "waiting_for": [ALICE, {"role": "owner", "handle": "@olivia"}]}
  muted = client.post(f"/api/chats/{chat_id}/input-requests/mute", headers=auth, json={
    "muted": True, "requests": [{"request_id": request_row("budget").id, "revision": 1}]})
  assert muted.status_code == 200, muted.text
  assert _handoff(chat_id) == {**WAITING, "waiting_for": [ALICE]}


@pytest.mark.parametrize("how, reason", [
  ("leaves", "@alice left this chat"), ("is removed", "@alice no longer has access to this chat"),
])
def test_the_agent_goes_on_when_nobody_is_left_to_answer(  # noqa: F811
  client, auth, db, guest, waiting, started, how, reason,
):
  chat_id = waiting(("tone", "@alice"))
  _goes(client, auth, chat_id, guest, how)
  assert started == [chat_id]
  db.expire_all()
  run = db.query(models.ChatRun).filter_by(chat_id=chat_id).order_by(models.ChatRun.started_at.desc()).first()
  assert (run.goal_id, run.status) == ("goal-page", "running")
  told = list(transcript_rows.history(db.get(models.Chat, chat_id)))[-1]
  assert told["hidden"] and (told["kind"], told["continuation_reason"]) == ("continuation", "question_closed")
  assert f"tone: {reason}" in told["content"]
  assert _settled(chat_id, "tone")["reason"] == reason


@pytest.mark.parametrize("questions, goal_status", [
  ((("tone", "@alice"), ("size", "anyone")), "open"),  # someone can still answer the other
  ((("tone", "@alice"),), "stopped"),  # paused on purpose
  ((("tone", "anyone"),), "open"),  # nothing closed
])
def test_a_goal_with_another_next_step_is_left_alone(client, auth, guest, waiting, started, questions, goal_status):  # noqa: F811
  chat_id = waiting(*questions, goal_status=goal_status)
  _goes(client, auth, chat_id, guest, "is removed")
  assert started == [] and _queued(chat_id) == []


def _queued(chat_id):
  with SessionLocal() as session:
    return [row.get("continuation_reason") for row in session.get(models.Chat, chat_id).pending_messages or []]


@pytest.fixture
def leaves_during(client, auth, guest, monkeypatch):  # noqa: F811
  """@alice goes while the turn ``run_id`` runs, then it ends; ``meanwhile``
  is what else happens before that. Returns the turn that follows it."""
  def end(chat_id, run_id, meanwhile=lambda: None):
    monkeypatch.setattr("app.chat.is_chat_running", lambda _id: True)
    _goes(client, auth, chat_id, guest, "leaves")
    assert _queued(chat_id) == ["question_closed"]
    meanwhile()
    following = []
    asyncio.run(complete_turn(chat_id, monkeypatch, run_id, "Done.", schedule=lambda **turn: following.append(turn)))
    assert _queued(chat_id) == []
    return following
  return end


def test_the_agent_goes_on_after_answering_someone_else(db, guest, waiting, started, leaves_during):  # noqa: F811
  """An ordinary message is being answered when the only one who could move the Goal goes."""
  chat_id = waiting(("tone", "@alice"))
  start_run(db, chat_id, "unrelated", "What is the weather?")
  assert db.get(models.ChatRun, "unrelated").goal_id is None
  [following] = leaves_during(chat_id, "unrelated")
  assert started == []
  assert following["next_user"]["continuation_reason"] == "question_closed"
  assert "tone: @alice left this chat" in following["next_user"]["content"]
  db.expire_all()
  run = db.get(models.ChatRun, following["run_token"])
  assert (run.goal_id, run.status, run.root_run_id) == ("goal-page", "running", "goal-run")


def test_the_goals_own_turn_is_told_right_after_it(db, guest, waiting, leaves_during):  # noqa: F811
  chat_id = waiting(("tone", "@alice"))
  start_run(db, chat_id, "goal-again", "What else do you need?")
  run = db.get(models.ChatRun, "goal-again")
  run.goal_id, run.goal_objective, run.provider_execution_admitted = "goal-page", "Finish the page", True
  db.commit()
  [following] = leaves_during(chat_id, "goal-again")
  assert following["next_user"]["continuation_reason"] == "question_closed"


def test_a_paused_chat_keeps_it_until_it_goes_on(client, auth, db, guest, waiting, started, monkeypatch):  # noqa: F811
  chat_id = waiting(("tone", "@alice"))
  monkeypatch.setattr("app.chat.programmatic_start_blocker", lambda *_a, **_k: "provider_park")
  _goes(client, auth, chat_id, guest, "leaves")
  assert started == [] and _queued(chat_id) == ["question_closed"]


@pytest.mark.parametrize("what", ["asks everyone", "finishes the Goal"])
def test_nothing_follows_when_the_goal_was_taken_up_meanwhile(db, guest, waiting, leaves_during, what):  # noqa: F811
  chat_id = waiting(("tone", "@alice"))
  start_run(db, chat_id, "unrelated", "What is the weather?")

  def meanwhile():
    with SessionLocal() as session:
      if what == "asks everyone":
        requests.record_request(session, chat_id=chat_id, run_id="goal-run", goal_id="goal-page", key="size",
                                spec={"prompt": "How long?", "for": "anyone"})
        request = session.query(models.OwnerInputRequest).filter_by(key="size").one()
        request.shown_revision = request.revision
      else:
        session.get(models.ChatGoal, "goal-page").status = "completed"
      session.commit()

  assert leaves_during(chat_id, "unrelated", meanwhile) == []


@pytest.fixture
def plain_question(chat, db, monkeypatch, guest):  # noqa: F811
  """The chat's turn, without a Goal, asked @alice something and ended."""
  chat_id = chat.id
  start_run(db, chat_id, "asking")
  db.get(models.ChatRun, "asking").provider_execution_admitted = True
  db.commit()

  def end(*others):
    for key, person in (("tone", "@alice"), *others):
      requests.record_request(db, chat_id=chat_id, run_id="asking", goal_id=None, key=key,
                              spec={"prompt": f"What about the {key}?", "for": person})
    asyncio.run(complete_turn(chat_id, monkeypatch, "asking", "Over to you."))
    db.expire_all()
    return chat_id
  return end


def test_work_without_a_goal_goes_on_too(client, auth, db, guest, plain_question, started, monkeypatch):  # noqa: F811
  chat_id = plain_question()
  # A Goal the chat has had since is not what the question was for.
  start_run(db, chat_id, "goal-run", "Finish the page")
  db.get(models.ChatRun, "goal-run").goal_id = "goal-page"
  db.add(models.ChatGoal(id="goal-page", chat_id=chat_id, objective="Finish the page", status="open", revision=1,
                         plan_json={"version": 1, "tasks": []}))
  db.commit()
  asyncio.run(complete_turn(chat_id, monkeypatch, "goal-run", "Working on it."))
  _goes(client, auth, chat_id, guest, "leaves")
  assert started == [chat_id]
  db.expire_all()
  told = list(transcript_rows.history(db.get(models.Chat, chat_id)))[-1]
  assert told["continuation_reason"] == "question_closed" and "tone: @alice left this chat" in told["content"]
  run = db.query(models.ChatRun).filter_by(chat_id=chat_id).order_by(models.ChatRun.started_at.desc()).first()
  assert run.id not in ("asking", "goal-run") and run.goal_id is None


def test_work_without_a_goal_goes_on_after_the_running_turn(db, guest, plain_question, started, leaves_during):  # noqa: F811
  chat_id = plain_question()
  start_run(db, chat_id, "unrelated", "What is the weather?")
  [following] = leaves_during(chat_id, "unrelated")
  db.expire_all()
  run = db.get(models.ChatRun, following["run_token"])
  assert started == [] and (run.goal_id, run.root_run_id) == (None, "asking")


def test_work_without_a_goal_waits_for_its_other_question(client, auth, guest, plain_question, started):  # noqa: F811
  chat_id = plain_question(("size", "anyone"))
  _goes(client, auth, chat_id, guest, "leaves")
  assert started == [] and _queued(chat_id) == []


@pytest.mark.parametrize("op", ["add", "update"])
def test_nobody_is_asked_after_they_left(client, chat, db, guest, run_auth, ask, monkeypatch, op):  # noqa: F811
  """They go between the look for them and the write that names them."""
  if op == "update":
    ask("tone")
  before = request_row("tone").revision if op == "update" else None
  find = requests._addressed

  def goes_meanwhile(session, chat_id, spec):
    found = find(session, chat_id, spec)
    session.rollback()
    with SessionLocal() as other:
      chat_shares.remove(other, other.get(models.ChatShareMember, guest["member"]))
    return found

  monkeypatch.setattr(requests, "_addressed", goes_meanwhile)
  refused = edit(client, chat.id, run_auth, op=op, key="tone", **(QUESTION if op == "add" else {}), **{"for": "@alice"})
  assert refused.status_code == 422 and "@alice is not in this chat" in refused.text
  if op == "add":
    assert db.query(models.OwnerInputRequest).filter_by(key="tone").count() == 0
  else:
    assert request_row("tone").revision == before and "for" not in request_row("tone").spec_json


@pytest.mark.parametrize("change, closes", [("asked them", True), ("opened to anyone", False)])
def test_leaving_goes_by_the_questions_as_they_are_when_it_is_written(chat, db, guest, change, closes):  # noqa: F811
  """The agent's change lands between the start of their leaving and its first write."""
  chat_id, member = chat.id, db.get(models.ChatShareMember, guest["member"])

  def edit_question(session, person):
    requests.record_request(session, chat_id=chat_id, run_id=None, goal_id=None, key="tone",
                            spec={**QUESTION, "for": person})

  if not closes:
    edit_question(db, "@alice")
  changed = []

  def change_meanwhile(*_):
    if not changed:
      changed.append(True)
      with SessionLocal() as other:
        edit_question(other, "@alice" if closes else "anyone")

  event.listen(db, "before_flush", change_meanwhile)
  try:
    chat_shares.leave(db, member)
  finally:
    event.remove(db, "before_flush", change_meanwhile)
  assert changed and request_row("tone").status == ("withdrawn" if closes else "open")
