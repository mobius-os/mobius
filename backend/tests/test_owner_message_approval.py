"""The owner's approval given in chat, cited instead of an approval card.

A guarded GitHub action may cite a message the owner typed in their own
session, in the conversation taking the action. The server checks only
provenance: the chat writer stamped the stored row as owner-typed when it
accepted it (an HMAC over the chat, cid, owner and words), and the row is in
the acting chat's transcript with those words. A merge or opening for review
adds the server's own conditions. Every other guard of the apply path stays.
"""
import asyncio
from datetime import timedelta

import pytest
from fastapi import HTTPException

from app import auth as auth_mod
from app import contribution_review_runs as reviews
from app import models, owner_typed_messages, transcript_rows
from app import owner_input_requests as requests
from app.chat_writer import (
  AppendPending, CancelPending, ReplaceTranscript, StartTurn, UpdatePending, get_writer,
)
from app.deps import Principal, is_owner_typed_principal
from app.routes import chats_stream
from app.routes import contribution_reviews as routes
from tests.test_chat_approved_review_actions import (  # noqa: F401
  answer, apply, ask, proposed, push_intent, refused,
)
from tests.test_contribution_review_runs import ITEM, SHA, BASE, setup  # noqa: F401

YES = "Yes, push that repair and merge it once the review is all clear."
STAMP = owner_typed_messages.STAMP


def run(command):
  return get_writer().submit(command).result(timeout=5)


def queued(db, chat_id, cid):
  db.expire_all()
  chat = db.get(models.Chat, chat_id)
  return next((m for m in chat.pending_messages or [] if m.get("cid") == cid), None)


def cite(db, principal, chat_id, **ref):
  return owner_typed_messages.verify(db, principal, owner_typed_messages.OwnerMessageCitation(
    chat_id=chat_id, **ref))


def status(call, *args) -> tuple[int, object]:
  with pytest.raises(HTTPException) as caught:
    call(*args)
  return caught.value.status_code, caught.value.detail


# -- Only the owner's own session is stamped ---------------------------------------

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
  assert chats_stream._owner_typed_by(Principal(owner=None, app_id=None)) is None


def test_the_send_route_stamps_the_owners_message_and_never_an_agents(client, auth, chat, db, monkeypatch):
  # A running chat queues each send through the writer's AppendPending.
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  sent = client.post(f"/api/chats/{chat.id}/messages", headers=auth, json={"content": YES, "cid": "owner-yes"})
  assert sent.status_code in (200, 202), sent.text
  owner = db.query(models.Owner).first()
  mark = owner_typed_messages.stamped_by(chat.id, queued(db, chat.id, "owner-yes"))
  assert mark is not None and mark["owner_id"] == owner.id

  db.add(models.ChatRun(id="agent-run", chat_id=chat.id, status="running"))
  db.commit()
  token = auth_mod.create_agent_token(chat_id=chat.id, owner_username=owner.username,
                                      token_epoch=owner.token_epoch, run_id="agent-run",
                                      expires_delta=timedelta(minutes=5))
  sent = client.post(f"/api/chats/{chat.id}/messages", headers={"Authorization": f"Bearer {token}"},
                     json={"content": YES, "cid": "agent-yes"})
  assert sent.status_code in (200, 202), sent.text
  assert STAMP not in queued(db, chat.id, "agent-yes")


def test_the_writer_stamps_only_plain_owner_words_and_strips_supplied_stamps(chat, db):
  owner = db.query(models.Owner).first()
  for cid, extra in (("plain", {}), ("hidden", {"hidden": True}), ("resume", {"kind": "continuation"})):
    run(AppendPending(chat_id=chat.id, run_token="", owner_input=True, owner_typed_by=owner.id,
                      user_msg={"role": "user", "content": YES, "ts": 1, "cid": cid, **extra}))
  forged = dict(queued(db, chat.id, "plain")[STAMP])
  # An agent's row (no owner input) is never stamped, even if a typed-by id leaked in,
  # and a stamp a caller supplies is always replaced.
  run(AppendPending(chat_id=chat.id, run_token="", owner_typed_by=owner.id,
                    user_msg={"role": "user", "content": YES, "ts": 2, "cid": "agent", STAMP: forged}))
  run(AppendPending(chat_id=chat.id, run_token="", owner_input=True,
                    user_msg={"role": "user", "content": YES, "ts": 3, "cid": "untyped", STAMP: forged}))
  stamped = {cid for cid in ("plain", "hidden", "resume", "agent", "untyped")
             if owner_typed_messages.stamped_by(chat.id, queued(db, chat.id, cid))}
  assert stamped == {"plain"}
  assert STAMP not in queued(db, chat.id, "untyped")


def test_edits_keep_the_stamp_only_when_the_owner_typed_both_versions(chat, db):
  owner = db.query(models.Owner).first()
  run(AppendPending(chat_id=chat.id, run_token="", owner_input=True, owner_typed_by=owner.id,
                    user_msg={"role": "user", "content": "Merge it", "ts": 1, "cid": "mine"}))
  run(AppendPending(chat_id=chat.id, run_token="",
                    user_msg={"role": "user", "content": "Agent text", "ts": 2, "cid": "theirs"}))
  # The owner edits their own message: re-stamped over the new words.
  run(UpdatePending(chat_id=chat.id, run_token="", cid="mine", content=YES,
                    owner_input=True, owner_typed_by=owner.id))
  assert owner_typed_messages.stamped_by(chat.id, queued(db, chat.id, "mine")) is not None
  # The owner edits text an agent queued: still not owner-typed.
  run(UpdatePending(chat_id=chat.id, run_token="", cid="theirs", content=YES,
                    owner_input=True, owner_typed_by=owner.id))
  assert STAMP not in queued(db, chat.id, "theirs")
  # Anyone else's edit drops the owner's stamp.
  run(UpdatePending(chat_id=chat.id, run_token="", cid="mine", content="Do not merge"))
  assert STAMP not in queued(db, chat.id, "mine")


@pytest.fixture
def typed_turn(chat, db):
  """The owner's typed message as the first row of a chat, and that chat's live agent."""
  owner = db.query(models.Owner).first()
  run(StartTurn(chat_id=chat.id, run_token="typed-run", owner_input=True, owner_typed_by=owner.id,
                user_msg={"role": "user", "content": YES, "ts": 1, "cid": "yes"}))
  db.expire_all()
  return chat, owner, Principal(owner=owner, app_id=None, chat_id=chat.id, run_id="typed-run")


def test_a_sent_message_is_citable_and_a_queued_or_cancelled_one_is_not(typed_turn, db):
  chat, owner, agent = typed_turn
  record = cite(db, agent, chat.id, cid="yes")
  assert record["excerpt"] == YES and record["index"] == 0
  assert cite(db, agent, chat.id, index=0)["cid"] == "yes"
  run(AppendPending(chat_id=chat.id, run_token="", owner_input=True, owner_typed_by=owner.id,
                    user_msg={"role": "user", "content": YES, "ts": 2, "cid": "later"}))
  assert status(lambda: cite(db, agent, chat.id, cid="later"))[0] == 404  # still queued
  run(CancelPending(chat_id=chat.id, run_token="", cid="later"))
  assert status(lambda: cite(db, agent, chat.id, cid="later"))[0] == 404


def test_only_the_acting_chat_can_be_cited(typed_turn, db):
  chat, owner, _agent = typed_turn
  elsewhere = Principal(owner=owner, app_id=None, chat_id="another-chat", run_id="other")
  code, detail = status(lambda: cite(db, elsewhere, chat.id, cid="yes"))
  assert code == 403 and detail == owner_typed_messages.NOT_ACTING_CHAT


def test_a_dropped_row_cannot_be_revived_by_sending_its_old_copy(typed_turn, db):
  chat, _owner, agent = typed_turn
  stored = transcript_rows.read_all(db, db.get(models.Chat, chat.id))
  original = dict(stored[0])
  run(ReplaceTranscript(chat_id=chat.id, run_token="", messages=[]))
  assert status(lambda: cite(db, agent, chat.id, cid="yes"))[0] == 404
  # Re-sending the exact stamped copy, same cid and words, carries no stamp now.
  run(ReplaceTranscript(chat_id=chat.id, run_token="", messages=[original]))
  db.expire_all()
  assert STAMP not in transcript_rows.at(db, chat.id, 0)
  assert status(lambda: cite(db, agent, chat.id, cid="yes"))[0] == 403


def test_a_replacement_that_keeps_the_row_keeps_its_stamp_but_not_new_words(typed_turn, db):
  chat, _owner, agent = typed_turn
  original = dict(transcript_rows.read_all(db, db.get(models.Chat, chat.id))[0])
  reply = {"role": "assistant", "content": "Done", "ts": 2}
  run(ReplaceTranscript(chat_id=chat.id, run_token="", messages=[original, reply]))
  assert cite(db, agent, chat.id, cid="yes")["excerpt"] == YES
  run(ReplaceTranscript(chat_id=chat.id, run_token="", messages=[{**original, "content": "Merge everything"}]))
  assert status(lambda: cite(db, agent, chat.id, cid="yes"))[0] == 403


def test_a_duplicate_cid_must_be_cited_by_position(typed_turn, db):
  chat, _owner, agent = typed_turn
  original = dict(transcript_rows.read_all(db, db.get(models.Chat, chat.id))[0])
  copy = {key: value for key, value in original.items() if key != STAMP}
  run(ReplaceTranscript(chat_id=chat.id, run_token="", messages=[copy, original]))
  assert status(lambda: cite(db, agent, chat.id, cid="yes"))[0] == 409
  assert status(lambda: cite(db, agent, chat.id, index=0))[0] == 403  # the unstamped twin
  assert cite(db, agent, chat.id, index=1)["excerpt"] == YES


# -- Citing on a guarded action ----------------------------------------------------

def say(db, chat_id, owner_id, content=YES, cid="yes", *, typed=True, typed_by=None, **extra):
  """Put a message in ``chat_id``'s transcript; stamped as the writer would when the owner typed it."""
  message = {"role": "user", "content": content, "ts": 5, "cid": cid, **extra}
  if typed:
    owner_typed_messages.stamp(chat_id, message, typed_by or owner_id)
  transcript_rows.append(db, chat_id, message)
  db.commit()
  return message


def with_citation(intent, chat_id="review-chat", **ref):
  return routes.ChatStatusIntent(**{**intent.model_dump(), "owner_message": {
    "chat_id": chat_id, **(ref or {"cid": "yes"})}})


def records(db, chat_id):
  return [m for m in transcript_rows.read_all(db, db.get(models.Chat, chat_id))
          if isinstance(m, dict) and m.get("continuation_reason") == "owner_message_approval"]


FILE_LIST = ("\n\n[Files in this session:\n"
             "- shot [1].png \u2192 /data/chats/c/uploads/shot [1].png (image/png, 19 KB)"
             " \u2014 attached to this message]")


def test_a_message_of_only_files_approves_nothing(proposed):
  db, row, principal, attempt, _pushes = proposed
  say(db, row.chat_id, principal.owner.id, FILE_LIST)
  code, detail = status(lambda: ask(db, principal, with_citation(push_intent(row, attempt))))
  assert code == 403 and detail == owner_typed_messages.NO_WORDS
  assert records(db, row.chat_id) == []


def test_the_quoted_approval_leaves_out_the_file_list_the_send_path_adds(proposed):
  db, row, principal, attempt, _pushes = proposed
  content = YES + FILE_LIST
  say(db, row.chat_id, principal.owner.id, content)
  asked = ask(db, principal, with_citation(push_intent(row, attempt)))
  assert asked["owner_message"]["excerpt"] == YES
  # The audit hash still covers the stored message, file list included.
  assert asked["owner_message"]["content_sha256"] == owner_typed_messages.content_sha256(content)
  [record] = records(db, row.chat_id)
  assert record["owner_answers"][0]["text"] == f"\u201c{YES}\u201d"


def test_an_owner_typed_message_approves_the_exact_push_once_and_shows_it(proposed):
  db, row, principal, attempt, pushes = proposed
  say(db, row.chat_id, principal.owner.id)
  intent = with_citation(push_intent(row, attempt))
  asked = ask(db, principal, intent)
  assert asked["state"] == "approved_by_owner_message"
  assert asked["owner_message"]["excerpt"] == YES and asked["owner_message"]["cid"] == "yes"
  saved = db.get(models.OwnerInputRequest, asked["approval_id"])
  assert saved.status == "answered" and saved.answered_by == requests.OWNER_MESSAGE_ANSWER
  assert not requests.open_requests(db, row.chat_id)  # no card waits on the owner
  # The owner sees, in this chat, which action their words approved.
  [record] = records(db, row.chat_id)
  assert record["hidden"] is True
  assert record["owner_answers"] == [{"key": saved.key, "kind": "approval", "prompt": saved.spec_json["prompt"],
                                      "selected": [requests.OWNER_MESSAGE_APPROVED], "text": f"\u201c{YES}\u201d"}]
  result = apply(db, principal, asked["approval_id"], intent)
  assert pushes == [1]
  assert result["repair"]["chat_approval"]["owner_message"]["excerpt"] == YES
  assert refused(apply, db, principal, asked["approval_id"], intent) == 409  # one use
  assert pushes == [1]


def test_a_message_can_be_cited_by_its_position(proposed):
  db, row, principal, attempt, pushes = proposed
  transcript_rows.append(db, row.chat_id, {"role": "assistant", "content": "Ready", "ts": 4})
  say(db, row.chat_id, principal.owner.id)
  assert ask(db, principal, with_citation(push_intent(row, attempt), index=1))["owner_message"]["index"] == 1


def test_an_unstamped_message_approves_nothing(proposed):
  db, row, principal, attempt, pushes = proposed
  say(db, row.chat_id, principal.owner.id, typed=False)
  assert refused(ask, db, principal, with_citation(push_intent(row, attempt))) == 403
  assert not db.query(models.OwnerInputRequest).filter_by(chat_id=row.chat_id).count()
  assert not records(db, row.chat_id) and pushes == []


def test_another_owners_stamp_approves_nothing(proposed):
  db, row, principal, attempt, pushes = proposed
  say(db, row.chat_id, principal.owner.id, typed_by=principal.owner.id + 100)
  assert refused(ask, db, principal, with_citation(push_intent(row, attempt))) == 403


def test_a_message_in_another_chat_approves_nothing(proposed):
  db, row, principal, attempt, pushes = proposed
  from app.chat_writer import create_chat
  db.add(create_chat(id="other-chat", title="Other"))
  db.commit()
  say(db, "other-chat", principal.owner.id)
  with pytest.raises(HTTPException) as caught:
    ask(db, principal, with_citation(push_intent(row, attempt), chat_id="other-chat"))
  assert caught.value.status_code == 403 and caught.value.detail == owner_typed_messages.NOT_ACTING_CHAT


@pytest.mark.parametrize("extra", [{"hidden": True}, {"kind": "continuation"}, {"_agent_input": True}])
def test_only_a_plain_visible_owner_row_counts(proposed, extra):
  db, row, principal, attempt, pushes = proposed
  message = {"role": "user", "content": YES, "ts": 5, "cid": "yes"}
  owner_typed_messages.stamp(row.chat_id, message, principal.owner.id)
  transcript_rows.append(db, row.chat_id, {**message, **extra})
  db.commit()
  assert refused(ask, db, principal, with_citation(push_intent(row, attempt))) == 403


def test_an_assistant_row_is_never_citable(proposed):
  db, row, principal, attempt, pushes = proposed
  transcript_rows.append(db, row.chat_id, {"role": "assistant", "content": YES, "ts": 5})
  db.commit()
  assert refused(ask, db, principal, with_citation(push_intent(row, attempt), index=0)) == 403


@pytest.mark.parametrize("change", ["rewrite", "delete"])
def test_changed_or_deleted_words_withdraw_the_approval_before_it_is_spent(proposed, change):
  db, row, principal, attempt, pushes = proposed
  say(db, row.chat_id, principal.owner.id)
  intent = with_citation(push_intent(row, attempt))
  asked = ask(db, principal, intent)
  stored = transcript_rows.read_all(db, db.get(models.Chat, row.chat_id))
  kept = [m for m in stored if m.get("cid") != "yes"]
  if change == "rewrite":
    kept = [{**stored[0], "content": "No, wait."}, *kept]
  run(ReplaceTranscript(chat_id=row.chat_id, run_token="", messages=kept))
  db.expire_all()
  assert refused(apply, db, principal, asked["approval_id"], intent) in (403, 404)
  assert pushes == []


def test_the_owners_message_settles_an_open_card_for_the_same_action(proposed):
  db, row, principal, attempt, pushes = proposed
  intent = push_intent(row, attempt)
  card = ask(db, principal, intent)
  assert card["state"] == "waiting_for_owner"
  say(db, row.chat_id, principal.owner.id)
  settled = ask(db, principal, with_citation(intent))
  assert settled["approval_id"] == card["approval_id"]
  assert settled["state"] == "approved_by_owner_message" and len(records(db, row.chat_id)) == 1
  apply(db, principal, card["approval_id"], intent)
  assert pushes == [1]


def test_a_helper_cannot_cite_the_owner(proposed):
  db, row, principal, attempt, pushes = proposed
  say(db, row.chat_id, principal.owner.id)
  helper = Principal(owner=principal.owner, app_id=None, chat_id=row.chat_id, run_id=principal.run_id,
                     delegation_id="child")
  assert refused(ask, db, helper, with_citation(push_intent(row, attempt))) == 403
  assert pushes == []



# -- Words typed on a request card count like a message -----------------------------

def card_row(chat_id, owner_id, *replies, cid="answers", typed=True):
  """A row of answers as the writer builds it: each reply is (request id, question, text or None for a pick)."""
  message = {"role": "user", "hidden": True, "kind": "continuation", "continuation_reason": "question_answer",
             "content": "The owner answered", "ts": 6, "cid": cid, "owner_answers": [
               {"key": "k", "kind": "approval", "prompt": question, "asked": {"id": request_id, "revision": 1},
                **({"text": text} if text else {"selected": ["Not now"]})}
               for request_id, question, text in replies]}
  if typed:
    owner_typed_messages.stamp(chat_id, message, owner_id)
  return message


def reply_on_card(db, chat_id, owner_id, *replies, queued=False, **row):
  """Save such a row, and each request as the owner's answer leaves it."""
  message = card_row(chat_id, owner_id, *replies, **row)
  for request_id, question, text in replies:
    request = db.get(models.OwnerInputRequest, request_id)
    if request is None:
      request = models.OwnerInputRequest(id=request_id, chat_id=chat_id, key=request_id, revision=1, status="open",
                                         spec_json={"kind": "approval", "prompt": question}, blocks_json={})
      db.add(request)
    if text is None:
      request.status, request.answered_by, request.answer_json = "answered", requests.OWNER_ANSWER, {"selected": ["1"]}
  if queued:
    chat = db.get(models.Chat, chat_id)
    chat.pending_messages = [*(chat.pending_messages or []), message]
  else:
    transcript_rows.append(db, chat_id, message)
  db.commit()
  return message


def test_words_typed_on_a_card_approve_once_and_the_owner_sees_the_question(proposed):
  db, row, principal, attempt, pushes = proposed
  reply_on_card(db, row.chat_id, principal.owner.id, ("req-1", "Push the repair?", YES), ("req-2", "Name?", "Ada"))
  intent = with_citation(push_intent(row, attempt), request_id="req-1")
  asked = ask(db, principal, intent)
  assert asked["state"] == "approved_by_owner_message"
  assert (asked["owner_message"]["excerpt"], asked["owner_message"]["question"]) == (YES, "Push the repair?")
  [record] = records(db, row.chat_id)
  assert record["owner_answers"][0]["text"] == (
    f"\u201c{YES}\u201d (your reply to \u201cPush the repair?\u201d)")
  apply(db, principal, asked["approval_id"], intent)
  assert pushes == [1]
  assert refused(apply, db, principal, asked["approval_id"], intent) == 409


def test_words_typed_on_the_actions_own_card_settle_it(proposed):
  db, row, principal, attempt, pushes = proposed
  card = ask(db, principal, push_intent(row, attempt))
  reply_on_card(db, row.chat_id, principal.owner.id, (card["approval_id"], "Push?", YES))
  intent = with_citation(push_intent(row, attempt), request_id=card["approval_id"])
  assert ask(db, principal, intent)["approval_id"] == card["approval_id"]
  apply(db, principal, card["approval_id"], intent)
  assert pushes == [1]


def test_a_card_reply_the_owner_did_not_type_approves_nothing(proposed):
  db, row, principal, attempt, pushes = proposed
  intent = with_citation(push_intent(row, attempt), request_id="req-1")
  assert refused(ask, db, principal, intent) == 404
  stamped = reply_on_card(db, row.chat_id, principal.owner.id, ("other", "Merge?", YES))
  assert refused(ask, db, principal, intent) == 404  # another request's words
  # Neither unstamped words, nor another row's stamp, nor the row cited as a plain message counts.
  forged = reply_on_card(db, row.chat_id, principal.owner.id, ("req-1", "Push?", YES), cid="forged", typed=False)
  assert refused(ask, db, principal, intent) == 403
  transcript_rows.append(db, row.chat_id, {**forged, "cid": "answers-2", STAMP: stamped[STAMP]})
  db.commit()
  assert refused(ask, db, principal, intent) == 403
  assert refused(ask, db, principal, with_citation(push_intent(row, attempt), cid="answers")) == 403
  assert pushes == []


@pytest.mark.parametrize("change, code", [({"spec_json": {"kind": "approval", "app_approval": {"app_id": 1}}}, 403),
                                          ({"spec_json": {"kind": "approval", "tick_only": True}}, 403),
                                          ({"revision": 2}, 409)])
def test_words_on_a_card_that_needs_a_tick_or_was_reworded_approve_no_other_action(proposed, change, code):
  db, row, principal, attempt, pushes = proposed
  reply_on_card(db, row.chat_id, principal.owner.id, ("req-1", "Post this reply?", YES))
  request = db.get(models.OwnerInputRequest, "req-1")
  for name, value in change.items():
    setattr(request, name, value)
  db.commit()
  assert refused(ask, db, principal, with_citation(push_intent(row, attempt), request_id="req-1")) == code
  assert pushes == []


@pytest.mark.parametrize("disguise", [{}, {"hidden": True, "kind": "continuation"}])
def test_card_words_added_to_a_plain_typed_message_approve_nothing(proposed, disguise):
  # Its stamp covers "ok" alone, and a chat's agent can rewrite its transcript.
  db, row, principal, attempt, pushes = proposed
  reply_on_card(db, row.chat_id, principal.owner.id, ("req-1", "Push?", YES), typed=False)
  plain = say(db, row.chat_id, principal.owner.id, "ok")
  words = card_row(row.chat_id, principal.owner.id, ("req-1", "Push?", YES), typed=False)
  run(ReplaceTranscript(chat_id=row.chat_id, run_token="", messages=[
    {**plain, "continuation_reason": "question_answer", "owner_answers": words["owner_answers"], **disguise}]))
  db.expire_all()
  assert refused(ask, db, principal, with_citation(push_intent(row, attempt), request_id="req-1")) == 403
  assert pushes == []


@pytest.mark.parametrize("later, queued, code", [("No, wait.", False, 403), (None, False, 403),
                                                 ("No, wait.", True, 409), (None, True, 403)])
@pytest.mark.parametrize("typed", [True, False])  # False: typed while an app shows the chat
def test_a_later_answer_replaces_earlier_words_before_they_are_spent(proposed, later, queued, code, typed):
  db, row, principal, attempt, pushes = proposed
  yes = reply_on_card(db, row.chat_id, principal.owner.id, ("req-1", "Push the repair?", YES))
  intent = with_citation(push_intent(row, attempt), request_id="req-1")
  asked = ask(db, principal, intent)
  reply_on_card(db, row.chat_id, principal.owner.id, ("req-1", "Push the repair?", later), cid="later", queued=queued,
                typed=typed)
  assert refused(apply, db, principal, asked["approval_id"], intent) == code
  # A copy of the earlier yes moved to the end is no newer.
  transcript_rows.append(db, row.chat_id, yes)
  db.commit()
  assert refused(apply, db, principal, asked["approval_id"], intent) == code
  assert pushes == []


@pytest.mark.parametrize("change", ["text", "prompt"])
def test_a_card_reply_verifies_only_under_the_question_it_answered(change):
  message = {"role": "user", "hidden": True, "kind": "continuation", "continuation_reason": "question_answer",
             "cid": "answers", "owner_answers": [{"prompt": "Push?", "text": "Yes", "asked": {"id": "r"}}]}
  owner_typed_messages.stamp("c", message, 1)
  assert owner_typed_messages.stamped_by("c", message)
  message["owner_answers"][0][change] = "Merge everything"
  assert owner_typed_messages.stamped_by("c", message) is None


def test_the_stamp_mac_does_not_confuse_fields_that_contain_its_separators():
  """Shifting text across a field boundary changes the MAC (no delimiter-joined input)."""
  mac = owner_typed_messages._mac
  assert mac("chat:a", "b", 1, "t", "d") != mac("chat", "a:b", 1, "t", "d")
  assert mac("c", "x", 1, "t:1", "d") != mac("c", "x:1", 1, "t", "d")
  assert mac("c", "x", 1, "t", "d") == mac("c", "x", 1, "t", "d")

def test_a_citation_names_exactly_one_message():
  with pytest.raises(ValueError):
    owner_typed_messages.OwnerMessageCitation(chat_id="c")
  with pytest.raises(ValueError):
    owner_typed_messages.OwnerMessageCitation(chat_id="c", cid="x", index=0)
  with pytest.raises(ValueError):
    owner_typed_messages.OwnerMessageCitation(chat_id="c", cid="x", request_id="r")
  with pytest.raises(ValueError):
    owner_typed_messages.OwnerMessageCitation(chat_id="c", cid="x", answer="Yes")


# -- Merge and open for review add the server's own conditions ----------------------

GREEN = {"headRefOid": SHA, "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}}
PENDING = {"headRefOid": SHA, "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "PENDING"}}}]}}
NO_CHECKS = {"headRefOid": SHA, "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]}}


@pytest.fixture
def merging(proposed, monkeypatch):
  """A merge or readiness ask whose GitHub reads the test controls."""
  db, row, principal, _attempt, _pushes = proposed
  say(db, row.chat_id, principal.owner.id)
  facts = {"actor_id": 42, "author_id": 42, "base_sha": BASE, "checks": GREEN}
  monkeypatch.setattr(routes, "_read_cited_facts", lambda *a: dict(facts))

  async def sheet(_db, _principal, action, body):
    return {"headline": f"{action} {body.repo}#{body.number}", "context": "", "changes": None,
            "identity": {"repo": body.repo, "actor_id": 42}}
  monkeypatch.setattr(routes, "_chat_action_sheet", sheet)
  return db, row, principal, facts


def merge_intent(number=ITEM["number"], action="merge"):
  return with_citation(routes.ChatStatusIntent(action=action, payload={
    "repo": ITEM["repo"], "number": number, "head_sha": SHA}))


def all_clear(db, row, base=BASE):
  receipt = {"id": "receipt-1", "delegation_id": "reviewer-1", "state": "all_clear", "tests_passed": True,
             "head_sha": SHA, "base_sha": base}
  item = {**(row.outcomes_json or {}).get(reviews.key(ITEM), {}), "state": "all_clear", "head_sha": SHA,
          "independent_receipt_id": "receipt-1", "independent_reviews": [receipt]}
  row.outcomes_json = {**(row.outcomes_json or {}), reviews.key(ITEM): item}
  db.commit()


def test_outside_a_review_run_a_cited_merge_needs_the_owners_own_pr_with_green_checks(merging):
  db, row, principal, facts = merging
  outside = ITEM["number"] + 1  # not in this conversation's review run
  assert ask(db, principal, merge_intent(outside))["state"] == "approved_by_owner_message"
  for change, detail in (({"author_id": 7}, routes.CITED_NOT_OWN_PULL),
                         ({"checks": PENDING}, routes.CITED_CHECKS_NOT_GREEN),
                         ({"checks": NO_CHECKS}, routes.CITED_CHECKS_NOT_GREEN)):
    facts.update({"author_id": 42, "checks": GREEN, **change})
    with pytest.raises(HTTPException) as caught:
      ask(db, principal, merge_intent(outside + 1))
    assert caught.value.status_code == 403 and caught.value.detail == detail


@pytest.fixture
def own_card(merging):
  """The owner wrote YES on an agent's own card for merging a pull request, beside no other approval."""
  db, row, principal, _facts = merging
  outside = ITEM["number"] + 1

  def write(asked_about=1, options=("Yes", "No")):
    card = models.OwnerInputRequest(
      id="agent-card", chat_id=row.chat_id, key="merge-it", revision=1, status="open", blocks_json={},
      spec_json=requests.normalize_spec({"kind": "approval", "prompt": "Merge it?",
        "options": [{"label": label} for label in options],
        "work_key": f"github:{ITEM['repo']}:pr:{ITEM['number'] + asked_about}:{SHA}:merge".lower()}))
    db.add(card)
    db.commit()
    message = card_row(row.chat_id, principal.owner.id, ("agent-card", "Merge it?", YES))
    transcript_rows.append(db, row.chat_id, message)
    db.commit()
    return card

  def cite_it(**citation):
    return ask(db, principal, with_citation(routes.ChatStatusIntent(action="merge", payload={
      "repo": ITEM["repo"], "number": outside, "head_sha": SHA}), request_id="agent-card", **citation))
  return db, write, cite_it


@pytest.mark.parametrize("asked_about, options, chosen", [
  (1, ("Yes", "No"), "0"), (1, ("No", "Yes"), "1"),  # an agent orders its own options
  (2, ("Yes", "No"), None)])
def test_words_typed_on_an_agents_own_merge_card_answer_that_card_too(own_card, asked_about, options, chosen):
  db, write, cite_it = own_card
  card = write(asked_about, options)

  asked = cite_it(answer="Yes")

  db.refresh(card)
  assert asked["state"] == "approved_by_owner_message"
  assert (card.status, card.answered_by, (card.answer_json or {}).get("selected")) == (
    ("answered", "owner_message", [chosen]) if chosen else ("open", None, None))


@pytest.mark.parametrize("citation", [{}, {"answer": "Merge"}])
def test_an_agents_own_card_needs_the_option_the_words_chose(own_card, citation):
  db, write, cite_it = own_card
  card = write()

  with pytest.raises(HTTPException) as caught:
    cite_it(**citation)

  db.refresh(card)
  assert (caught.value.status_code, caught.value.detail) == (422, routes.WRITTEN_CARD_ANSWER)
  assert card.status == "open"


def test_a_newer_reply_on_the_agents_own_card_stops_the_older_yes(own_card, monkeypatch):
  db, write, cite_it = own_card
  card = write()
  conditions = routes._cited_conditions

  async def the_owner_writes_again(session, *args):
    evidence = await conditions(session, *args)
    assert requests.stage_fenced(session, card, card.revision)  # what saving a reply does to its request
    session.commit()
    return evidence
  monkeypatch.setattr(routes, "_cited_conditions", the_owner_writes_again)

  with pytest.raises(HTTPException) as caught:
    cite_it(answer="Yes")

  db.refresh(card)
  assert (caught.value.status_code, card.status) == (409, "open")
  assert db.query(models.OwnerInputRequest).filter_by(status="answered").count() == 0


def test_in_a_review_run_a_cited_merge_needs_the_independent_all_clear_on_the_live_base(merging):
  db, row, principal, facts = merging
  with pytest.raises(HTTPException) as caught:
    ask(db, principal, merge_intent())
  assert caught.value.detail == routes.CITED_NOT_REVIEWED
  all_clear(db, row)
  facts["base_sha"] = "c" * 40  # the target moved since the review
  with pytest.raises(HTTPException) as caught:
    ask(db, principal, merge_intent())
  assert caught.value.detail == routes.CITED_BASE_MOVED
  facts["base_sha"] = BASE
  assert ask(db, principal, merge_intent())["state"] == "approved_by_owner_message"



def test_a_private_review_receipt_never_clears_a_cited_merge(merging):
  """A review-only revision's private receipt is not action evidence, even on the exact head and base."""
  db, row, principal, _facts = merging
  all_clear(db, row)
  item = row.outcomes_json[reviews.key(ITEM)]
  private = {**item["independent_reviews"][0], "purpose": reviews.PRIVATE_REVIEW}
  row.outcomes_json = {**row.outcomes_json, reviews.key(ITEM): {**item, "independent_reviews": [private]}}
  db.commit()
  with pytest.raises(HTTPException) as caught:
    ask(db, principal, merge_intent())
  assert caught.value.status_code == 403 and caught.value.detail == routes.CITED_NOT_REVIEWED
  target = {"head_sha": SHA, "base_sha": BASE}
  action = {**private, "id": "action-receipt", "delegation_id": "action-reviewer"}
  action.pop("purpose")
  cleared = {**item, "independent_receipt_id": "action-receipt", "independent_reviews": [action, private]}
  assert routes._all_clear_receipt(cleared, target)["id"] == "action-receipt"

def test_a_cited_opening_for_review_needs_the_own_pr_but_not_checks(merging):
  db, row, principal, facts = merging
  outside = ITEM["number"] + 1
  facts["checks"] = None
  assert ask(db, principal, merge_intent(outside, "ready"))["state"] == "approved_by_owner_message"
  facts["author_id"] = 7
  with pytest.raises(HTTPException) as caught:
    ask(db, principal, merge_intent(outside + 1, "ready"))
  assert caught.value.detail == routes.CITED_NOT_OWN_PULL


def test_the_merge_rechecks_the_conditions_on_its_own_read_and_pins_the_reviewed_base():
  guard = routes._cited_merge_guard({"github_actor_id": "42", "base_sha": BASE}, SHA, 42)
  own = {"user": {"id": 42}}
  guard({"base_sha": BASE}, own, GREEN)
  for target, pull, checks, detail in (({"base_sha": "c" * 40}, own, GREEN, routes.CITED_BASE_MOVED),
                                       ({"base_sha": BASE}, own, PENDING, routes.CITED_CHECKS_NOT_GREEN),
                                       ({"base_sha": BASE}, {"user": {"id": 7}}, GREEN, routes.CITED_NOT_OWN_PULL)):
    with pytest.raises(HTTPException) as caught:
      guard(target, pull, checks)
    assert caught.value.detail == detail
