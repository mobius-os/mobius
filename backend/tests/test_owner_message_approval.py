"""The owner's approval given in chat, cited instead of an approval card.

A guarded GitHub action may cite a message the owner typed in their own
session. The server checks only provenance: the chat writer recorded the
message as owner-typed when it accepted it, the caller can read its chat, it
is a plain visible user message with the same words, and the owner who typed
it is the one the action acts for. Every other guard of the apply path stays.
"""
import asyncio
from datetime import timedelta

import pytest
from fastapi import HTTPException

from app import auth as auth_mod
from app import models, owner_typed_messages
from app import owner_input_requests as requests
from app.chat_writer import AppendPending, create_chat, get_writer
from app.deps import Principal, is_owner_typed_principal
from app.routes import chats_stream
from app.routes import contribution_reviews as routes
from tests.test_chat_approved_review_actions import (  # noqa: F401
  answer, apply, ask, proposed, push_intent, refused,
)
from tests.test_contribution_review_runs import setup  # noqa: F401

YES = "Yes, push that repair and merge it once the review is all clear."


# -- Provenance is recorded only for the owner's own session ---------------------

def test_only_the_owners_own_session_types_owner_messages():
  owner = models.Owner(id=1, username="o", hashed_password="x")
  assert is_owner_typed_principal(Principal(owner=owner, app_id=None))
  for other in (
    Principal(owner=owner, app_id=None, chat_id="c", run_id="r"),  # an agent's run bearer
    Principal(owner=owner, app_id=None, chat_id="c", run_id="r", delegation_id="d",
              delegation_chat="p"),  # a helper
    Principal(owner=owner, app_id=7, scope="app"),  # an app
    Principal(owner=owner, app_id=None, scope="chat_embed", chat_id="c"),  # an embedded session
  ):
    assert not is_owner_typed_principal(other)


def test_the_send_route_records_the_owners_message_and_never_an_agents(client, auth, chat, db, monkeypatch):
  # A running chat queues each send through the writer's AppendPending.
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  sent = client.post(f"/api/chats/{chat.id}/messages", headers=auth,
                     json={"content": YES, "cid": "owner-yes"})
  assert sent.status_code in (200, 202), sent.text
  row = db.get(models.OwnerTypedMessage, (chat.id, "owner-yes"))
  owner = db.query(models.Owner).first()
  assert row is not None and row.owner_id == owner.id
  assert row.content_sha256 == owner_typed_messages.content_sha256(YES)

  db.add(models.ChatRun(id="agent-run", chat_id=chat.id, status="running"))
  db.commit()
  token = auth_mod.create_agent_token(chat_id=chat.id, owner_username=owner.username,
                                      token_epoch=owner.token_epoch, run_id="agent-run",
                                      expires_delta=timedelta(minutes=5))
  sent = client.post(f"/api/chats/{chat.id}/messages", headers={"Authorization": f"Bearer {token}"},
                     json={"content": YES, "cid": "agent-yes"})
  assert sent.status_code in (200, 202), sent.text
  db.expire_all()
  assert db.get(models.OwnerTypedMessage, (chat.id, "agent-yes")) is None


def test_the_writer_records_only_plain_visible_words(chat, db):
  owner = db.query(models.Owner).first()
  for cid, extra in (("plain", {}), ("hidden", {"hidden": True}),
                     ("resume", {"kind": "continuation"})):
    get_writer().submit(AppendPending(
      chat_id=chat.id, run_token="", owner_input=True, owner_typed_by=owner.id,
      user_msg={"role": "user", "content": YES, "ts": 1, "cid": cid, **extra},
    )).result(timeout=5)
  get_writer().submit(AppendPending(
    chat_id=chat.id, run_token="", owner_input=True,
    user_msg={"role": "user", "content": YES, "ts": 2, "cid": "not-typed"},
  )).result(timeout=5)
  db.expire_all()
  recorded = {row.cid for row in db.query(models.OwnerTypedMessage).filter_by(chat_id=chat.id)}
  assert recorded == {"plain"}


# -- Citing the owner's message on a guarded action ------------------------------

def owner_chat(db, owner_id, messages, *, typed=(), chat_id="owner-chat", typed_by=None):
  """A chat with ``messages``; those at ``typed`` positions were typed by the owner."""
  chat = create_chat(id=chat_id, title="Owner chat", messages=messages)
  db.add(chat)
  db.flush()
  for index in typed:
    owner_typed_messages.stage(db, chat_id, messages[index], typed_by or owner_id)
  db.commit()
  return chat


def cite(intent, chat_id="owner-chat", **ref):
  return routes.ChatStatusIntent(**{**intent.model_dump(), "owner_message": {
    "chat_id": chat_id, **(ref or {"cid": "yes"})}})


def said(content=YES, cid="yes", **extra):
  return {"role": "user", "content": content, "ts": 5, "cid": cid, **extra}


def test_an_owner_typed_message_approves_the_exact_push_once(proposed):
  db, row, principal, attempt, pushes = proposed
  owner_chat(db, principal.owner.id, [said(), {"role": "assistant", "content": "On it", "ts": 6}], typed=[0])
  intent = cite(push_intent(row, attempt))
  asked = ask(db, principal, intent)
  assert asked["state"] == "approved_by_owner_message"
  assert asked["owner_message"]["excerpt"] == YES and asked["owner_message"]["cid"] == "yes"
  saved = db.get(models.OwnerInputRequest, asked["approval_id"])
  # Saved answered by the owner's message: no card is waiting on the owner.
  assert saved.status == "answered" and saved.answered_by == requests.OWNER_MESSAGE_ANSWER
  assert not requests.open_requests(db, row.chat_id)
  result = apply(db, principal, asked["approval_id"], intent)
  assert pushes == [1]
  assert result["repair"]["chat_approval"]["owner_message"]["excerpt"] == YES
  assert result["owner_message"]["cid"] == "yes"
  assert refused(apply, db, principal, asked["approval_id"], intent) == 409  # one use
  assert pushes == [1]


def test_a_message_can_be_cited_by_its_position(proposed):
  db, row, principal, attempt, pushes = proposed
  owner_chat(db, principal.owner.id, [{"role": "assistant", "content": "Ready", "ts": 4}, said()], typed=[1])
  asked = ask(db, principal, cite(push_intent(row, attempt), index=1))
  assert asked["owner_message"]["index"] == 1


def test_an_agent_written_message_approves_nothing(proposed):
  db, row, principal, attempt, pushes = proposed
  owner_chat(db, principal.owner.id, [said()])  # in the transcript, never recorded as owner-typed
  assert refused(ask, db, principal, cite(push_intent(row, attempt))) == 403
  assert not db.query(models.OwnerInputRequest).filter_by(chat_id=row.chat_id).count()
  assert pushes == []


def test_another_owners_message_approves_nothing(proposed):
  db, row, principal, attempt, pushes = proposed
  owner_chat(db, principal.owner.id, [said()], typed=[0], typed_by=principal.owner.id + 100)
  assert refused(ask, db, principal, cite(push_intent(row, attempt))) == 403
  assert pushes == []


def test_a_project_members_own_chat_is_not_readable_to_cite(proposed):
  db, row, principal, attempt, pushes = proposed
  owner_chat(db, principal.owner.id, [said()], typed=[0], chat_id="member-chat")
  db.add(models.ProjectGuestChat(chat_id="member-chat", member_id="member-1"))
  db.commit()
  with pytest.raises(HTTPException) as caught:
    ask(db, principal, cite(push_intent(row, attempt), chat_id="member-chat"))
  assert caught.value.status_code == 403 and caught.value.detail == owner_typed_messages.NOT_READABLE


@pytest.mark.parametrize("message", [
  {"role": "assistant", "content": YES, "ts": 5, "cid": "yes"},
  said(hidden=True),
  said(kind="continuation"),
])
def test_only_a_plain_visible_user_message_counts(proposed, message):
  db, row, principal, attempt, pushes = proposed
  chat = owner_chat(db, principal.owner.id, [message])
  # Even a provenance row cannot make these citable.
  db.add(models.OwnerTypedMessage(chat_id=chat.id, cid="yes", owner_id=principal.owner.id,
                                  content_sha256=owner_typed_messages.content_sha256(YES)))
  db.commit()
  assert refused(ask, db, principal, cite(push_intent(row, attempt), index=0)) == 403
  assert pushes == []


def test_changed_words_or_a_deleted_message_withdraw_the_approval(proposed):
  db, row, principal, attempt, pushes = proposed
  owner_chat(db, principal.owner.id, [said()], typed=[0])
  intent = cite(push_intent(row, attempt))
  asked = ask(db, principal, intent)
  # Someone else rewrites the cited words before the approval is spent.
  record = db.get(models.OwnerTypedMessage, ("owner-chat", "yes"))
  record.content_sha256 = owner_typed_messages.content_sha256("No, wait.")
  db.commit()
  assert refused(apply, db, principal, asked["approval_id"], intent) == 403
  assert pushes == []


def test_the_owners_message_settles_an_open_card_for_the_same_action(proposed):
  db, row, principal, attempt, pushes = proposed
  intent = push_intent(row, attempt)
  card = ask(db, principal, intent)
  assert card["state"] == "waiting_for_owner"
  owner_chat(db, principal.owner.id, [said()], typed=[0])
  settled = ask(db, principal, cite(intent))
  assert settled["approval_id"] == card["approval_id"]
  assert settled["state"] == "approved_by_owner_message"
  apply(db, principal, card["approval_id"], intent)
  assert pushes == [1]


def test_a_helper_cannot_cite_the_owner(proposed):
  db, row, principal, attempt, pushes = proposed
  owner_chat(db, principal.owner.id, [said()], typed=[0])
  helper = Principal(owner=principal.owner, app_id=None, chat_id=row.chat_id, run_id=principal.run_id,
                     delegation_id="child")
  assert refused(ask, db, helper, cite(push_intent(row, attempt))) == 403
  assert pushes == []


def test_a_citation_names_exactly_one_message():
  with pytest.raises(ValueError):
    owner_typed_messages.OwnerMessageCitation(chat_id="c")
  with pytest.raises(ValueError):
    owner_typed_messages.OwnerMessageCitation(chat_id="c", cid="x", index=0)
