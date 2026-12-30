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

from app import chat_shares, models, owner_input_requests as requests
from app.database import SessionLocal
from app.routes import chats_stream
from tests.owner_input_fixtures import (  # noqa: F401
  APPROVAL, QUESTION, answer, asking_run_id, complete_turn, edit, entry, item, no_wake, request_row, run_auth, shown,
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
