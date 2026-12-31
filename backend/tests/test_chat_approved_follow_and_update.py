"""Chat approval cards for following a sent pull request and for publishing one.

Each card is platform-written, pins the exact record, version and account, and
is spent once from a live top-level owner conversation. Neither apply writes to
GitHub: Follow writes the follow-up grant the owner's own Follow writes, and a
publish card mints the one chat_publish grant its route accepts from that
conversation (a send, a Ready or an update), in place of the owner's own press.
"""
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import contribution_autopilot as autopilot
from app import models, owner_input_requests as requests, owner_typed_messages, transcript_rows
from app.chat_writer import AppendPending, get_writer
from app.routes import contribution_owner_grants as grants
from app.routes import contribution_reviews as routes
from tests.test_chat_approved_review_actions import CONTRIBUTE_MANIFEST, answer, ask, apply, refused
from tests.test_contribution_follow import HEAD, MOVED_HEAD, _sent_record, _write, live_pull  # noqa: F401
from tests.test_contribution_review_runs import setup  # noqa: F401
from tests.test_contribution_direct_merge import NAME, NUMBER
from tests.test_owner_message_approval import reply_on_card, say, with_citation

CITED = {"chat_id": "review-chat", "cid": "m1"}


@pytest.fixture
def follow(setup, live_pull, monkeypatch):
  """Contribute, installed from its own repository, with an open PR sent without following."""
  db, _row, principal = setup
  db.get(models.App, 1).manifest_url = CONTRIBUTE_MANIFEST
  db.commit()
  record = _sent_record()
  _write(1, record)

  async def read_pull(_repo, _number):
    return {"state": "open", "title": "Reviewed fix", "user": {"login": "octocat"},
            "changed_files": 1, "additions": 2, "deletions": 0}

  monkeypatch.setattr(grants, "_read_pull", read_pull)
  return db, principal, record, live_pull


def follow_intent(**changes):
  return routes.ChatStatusIntent(action="follow", payload={
    "record_id": "rec1", "repo": NAME, "number": NUMBER, "head_sha": HEAD, "push_mode": "ask", **changes})


def grant_row(db):
  db.expire_all()
  return autopilot.get_row(db, 1, "rec1")


def test_follow_card_switches_following_on_once_at_the_version_shown(follow):
  db, principal, _record, _live = follow
  intent = follow_intent()
  approval_id = ask(db, principal, intent)["approval_id"]
  card = db.get(models.OwnerInputRequest, approval_id).spec_json
  assert card["prompt"] == f"Follow {NAME}#{NUMBER}"
  # The branch and version the pushes cover are read out, not only pinned.
  assert card["context"] == ("“Reviewed fix”\n"
                             "Branch: fix/x\n"
                             f"Version: {HEAD[:7]}, as it is on GitHub now\n"
                             f"Pushes: {grants.FOLLOW_MODES['ask']}\n"
                             "Replies: An agent may answer review comments on GitHub with your connected account.\n"
                             "Result: Stays on until you pause it or the pull request is merged or closed.")
  assert card["github_identity"]["head_sha"] == HEAD and card["github_identity"]["actor_id"] == "42"
  assert refused(apply, db, principal, approval_id, intent) == 403  # not answered yet
  assert grant_row(db) is None
  answer(db, approval_id)
  result = apply(db, principal, approval_id, intent)
  assert result["state"] == "following" and result["push_mode"] == "ask"
  row = grant_row(db)
  assert row.enabled and row.push_mode == "ask" and row.granted_head_sha == HEAD
  assert refused(apply, db, principal, approval_id, intent) == 409  # spent


def test_a_declined_follow_card_changes_nothing(follow):
  db, principal, _record, _live = follow
  intent = follow_intent()
  approval_id = ask(db, principal, intent)["approval_id"]
  answer(db, approval_id, "1")
  assert refused(apply, db, principal, approval_id, intent) == 403
  assert grant_row(db) is None


def test_a_branch_that_moved_after_the_tick_is_not_followed_and_the_tick_stands(follow):
  db, principal, _record, live = follow
  intent = follow_intent()
  approval_id = ask(db, principal, intent)["approval_id"]
  answer(db, approval_id)
  live["head_sha"] = MOVED_HEAD
  with pytest.raises(HTTPException) as caught:
    apply(db, principal, approval_id, intent)
  assert caught.value.status_code == 409 and routes.APPROVAL_STANDS in caught.value.detail
  assert grant_row(db) is None and db.get(models.OwnerInputRequest, approval_id).outcome_json is None
  live["head_sha"] = HEAD
  assert apply(db, principal, approval_id, intent)["state"] == "following"


def test_follow_card_changes_an_existing_grants_push_mode(follow):
  db, principal, record, _live = follow
  autopilot.stamp_grant(db, 1, "rec1", push_mode="auto", **grants.publication._autopilot_grant_fields(record))
  # The same mode needs no card: it is already set that way.
  assert refused(ask, db, principal, follow_intent(push_mode="auto", head_sha=None)) == 409
  intent = follow_intent(head_sha=None)
  approval_id = ask(db, principal, intent)["approval_id"]
  card = db.get(models.OwnerInputRequest, approval_id).spec_json
  assert card["prompt"] == f"Change how {NAME}#{NUMBER} is followed"
  granted = grant_row(db).granted_head_sha
  # The card names and pins the version and target the existing grant already covers.
  assert f"Branch: fix/x\nVersion: {granted[:7]}, the version it already follows\n" in card["context"]
  assert card["github_identity"]["head_sha"] == granted
  assert card["github_identity"]["grant_pin"]["granted_head_sha"] == granted
  answer(db, approval_id)
  assert apply(db, principal, approval_id, intent)["push_mode"] == "ask"
  assert grant_row(db).push_mode == "ask"


def test_a_grant_that_changed_after_the_tick_keeps_its_mode_and_the_tick_stands(follow):
  db, principal, record, _live = follow
  autopilot.stamp_grant(db, 1, "rec1", push_mode="ask", **grants.publication._autopilot_grant_fields(record))
  intent = follow_intent(push_mode="auto", head_sha=None)
  approval_id = ask(db, principal, intent)["approval_id"]
  answer(db, approval_id)
  row = grant_row(db)
  row.granted_head_sha = MOVED_HEAD  # re-granted for another version between the card and the tick's apply
  db.commit()
  with pytest.raises(HTTPException) as caught:
    apply(db, principal, approval_id, intent)
  assert caught.value.status_code == 409 and routes.APPROVAL_STANDS in caught.value.detail
  assert grant_row(db).push_mode == "ask"  # an old tick never turns on automatic pushes for another version


def test_a_follow_card_for_another_pull_request_is_refused(follow):
  db, principal, _record, _live = follow
  assert refused(ask, db, principal, follow_intent(number=NUMBER + 1)) == 409
  assert not db.query(models.OwnerInputRequest).count()


def test_only_the_card_approves_follow_never_a_cited_message():
  payload = {"record_id": "rec1", "repo": NAME, "number": NUMBER, "head_sha": HEAD, "push_mode": "ask"}
  with pytest.raises(ValueError, match="only on its own card"):
    routes.ChatStatusIntent(action="follow", payload=payload, owner_message=CITED)


def test_an_app_created_conversation_cannot_ask_to_follow(follow):
  db, principal, _record, _live = follow
  db.query(models.Chat).filter_by(id=principal.chat_id).update({"created_by_app_id": 1})
  db.commit()
  assert refused(ask, db, principal, follow_intent()) == 403
  assert grant_row(db) is None


# -- Publish card: a send, a Ready or an update -------------------------------------

NEXT = "c" * 40
FILES = [{"path": ".github/workflows/ci.yml", "status": "modified", "added": 1, "removed": 0, "binary": False,
          "submodule": False},
         {"path": "app.py", "status": "modified", "added": 1, "removed": 0, "binary": False, "submodule": False}]


def prepared_update(record, **plan):
  """The update a round prepared for the owner, with the PR text it was reviewed against (the live title and body)."""
  return {**record, "status": "prepared", "plan": {
    **record["plan"], "action": "pr_update", "head_sha": NEXT, "base_sha": "e" * 40,
    "title": "A better change", "body_draft": "New body", "diff_stat": "9 files changed, 99 insertions(+)",
    "pr_metadata": {"old_title": "A change", "old_body": "Body"}, **plan}}


def connect(user_id=42):
  from app import github_auth
  github_auth.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
  github_auth.STATE_PATH.write_text(json.dumps({"token": "gh-tok", "login": "octocat", "user_id": user_id,
                                                "scopes": ["public_repo", "workflow"]}))


@pytest.fixture
def update(follow, monkeypatch):
  db, principal, record, live = follow
  autopilot.stamp_grant(db, 1, "rec1", push_mode="ask", **grants.publication._autopilot_grant_fields(record))
  staged = prepared_update(record)
  _write(1, staged)
  connect()

  async def changes(_record, *, target, **asked):  # read from Git in the route; test_publish_approval reads a checkout
    assert target is None and asked["live"]["head_sha"] == live["head_sha"]
    return {"files": 2, "added": 2, "removed": 0, "list": FILES, "earlier_list": [], "commits": 1}

  monkeypatch.setattr(grants, "reviewed_changes", changes)
  return db, principal, staged, live


def update_intent(**changes):
  return routes.ChatStatusIntent(action="publish", payload={
    "record_id": "rec1", "operation": "update_existing", "head_sha": NEXT, **changes})


def press(db, principal, record):
  """update-existing's approval spend, for this caller and the exact record it confirms."""
  from app.github_contributions import PUBLICATION_APPROVAL_FIELDS
  grants.publication._spend_publish_approval(
    db, principal, 1, "rec1", "update_existing", {key: record.get(key) for key in PUBLICATION_APPROVAL_FIELDS})


def test_publish_card_quotes_the_update_and_lets_this_chat_send_it_once(update):
  db, principal, staged, _live = update
  intent = update_intent()
  approval_id = ask(db, principal, intent)["approval_id"]
  card = db.get(models.OwnerInputRequest, approval_id).spec_json
  assert card["prompt"] == f"Update {NAME}#{NUMBER} on GitHub"
  assert card["context"] == ("“A change”\n"
                             "Title, exactly as posted: A better change")
  # GitHub's page still shows the old text, so the card opens the prepared one.
  assert card["links"] == [{"label": "See it in Contribute", "url": "/shell/?app=contribute&intent=review%3Arec1"}]
  # The counts and files are Git's, not the record's diff_stat.
  assert requests.shown_whole(card) and card["changes"] == {"files": 2, "added": 2, "removed": 0}
  assert requests.typed_words_route(card) == "cite"  # words typed on it count once it was shown
  # update-existing refuses this conversation's agent until the owner ticks.
  assert refused(press, db, principal, staged) == 403
  answer(db, approval_id)
  result = apply(db, principal, approval_id, intent)
  assert result["state"] == "granted" and result["route"].endswith("/rec1/update-existing")
  assert result["request"]["expected_record"]["plan"]["head_sha"] == NEXT
  assert refused(apply, db, principal, approval_id, intent) == 409  # spent
  # Another record, another conversation, a helper or an app never spends it; this conversation spends it once.
  assert refused(press, db, principal, {**staged, "title": "Something else"}) == 403
  for other in (routes.Principal(owner=principal.owner, app_id=None, chat_id="other-chat", run_id="other-run"),
                routes.Principal(owner=principal.owner, app_id=None, chat_id=principal.chat_id,
                                 run_id=principal.run_id, delegation_id="child"),
                routes.Principal(owner=principal.owner, app_id=1, scope="app")):
    assert refused(press, db, other, staged) == 403
  press(db, principal, staged)
  assert refused(press, db, principal, staged) == 403


def test_a_chat_an_app_created_publishes_once_on_the_owners_tick(update):
  """A tick given in the app's own frame is refused for every platform card (stage_owner_answers)."""
  db, principal, staged, _live = update
  db.get(models.Chat, principal.chat_id).created_by_app_id = 1
  db.commit()
  intent = update_intent()
  approval_id = ask(db, principal, intent)["approval_id"]
  answer(db, approval_id)
  assert apply(db, principal, approval_id, intent)["state"] == "granted"
  press(db, principal, staged)
  assert refused(press, db, principal, staged) == 403


def show(db, chat_id):
  """A turn end shows this chat's open cards."""
  assert requests.stage_shown(db, db.get(models.Chat, chat_id), run=None, restart_requirement=None, stopped=False)
  db.commit()


def dismiss(db, chat_id, card_id):
  """The owner's "Not now" beside Submit: the card stays open."""
  assert requests.set_muted(db, chat_id, [(card_id, 1)], True)
  db.commit()


def test_a_message_typed_after_not_now_still_publishes(update):
  db, principal, _staged, _live = update
  card_id = ask(db, principal, update_intent())["approval_id"]
  show(db, principal.chat_id)
  dismiss(db, principal.chat_id, card_id)
  say(db, principal.chat_id, principal.owner.id, "ok, publish it after all")
  assert ask(db, principal, with_citation(update_intent(), principal.chat_id))["approval_id"] == card_id


def test_a_message_typed_after_its_card_was_shown_publishes_once(update):
  db, principal, staged, _live = update
  chat_id, owner_id = principal.chat_id, principal.owner.id
  approval_id = ask(db, principal, update_intent())["approval_id"]
  show(db, chat_id)
  say(db, chat_id, owner_id, "please update the PR on github")
  intent = with_citation(update_intent(), chat_id)
  asked = ask(db, principal, intent)
  assert (asked["approval_id"], asked["state"]) == (approval_id, "approved_by_owner_message")
  assert db.get(models.OwnerInputRequest, approval_id).status == "answered"
  assert apply(db, principal, approval_id, intent)["state"] == "granted"
  assert refused(apply, db, principal, approval_id, intent) == 409
  press(db, principal, staged)
  assert refused(press, db, principal, staged) == 403


def test_words_typed_on_the_publish_card_publish_and_words_on_another_card_do_not(update):
  db, principal, _staged, _live = update
  chat_id, owner_id = principal.chat_id, principal.owner.id
  approval_id = ask(db, principal, update_intent())["approval_id"]
  show(db, chat_id)
  reply_on_card(db, chat_id, owner_id, ("other", "Merge it?", "yes"), cid="other")
  assert refused(ask, db, principal, with_citation(update_intent(), chat_id, request_id="other")) == 403
  reply_on_card(db, chat_id, owner_id, (approval_id, "Update?", "approve, and tell me the limits"), cid="own")
  intent = with_citation(update_intent(), chat_id, request_id=approval_id)
  assert ask(db, principal, intent)["approval_id"] == approval_id
  assert apply(db, principal, approval_id, intent)["state"] == "granted"


@pytest.mark.parametrize("then_not_now", [False, True])
def test_a_reply_sent_from_the_publish_card_counts_until_a_later_not_now(update, then_not_now):
  """Through the chat writer, which touches the card and stamps the reply in one commit."""
  db, principal, _staged, _live = update
  chat_id = principal.chat_id
  card_id = ask(db, principal, update_intent())["approval_id"]
  show(db, chat_id)
  get_writer().submit(AppendPending(
    chat_id=chat_id, run_token="", owner_input=True, owner_typed_by=principal.owner.id,
    user_msg={"role": "user", "content": "", "ts": 7, "cid": "reply", "hidden": True, "kind": "continuation",
              "continuation_reason": "question_answer"},
    owner_answers=[{"request_id": card_id, "revision": 1, "text": "yes, publish it"}])).result(timeout=5)
  db.expire_all()
  chat = db.get(models.Chat, chat_id)
  [sent], chat.pending_messages = chat.pending_messages, []
  transcript_rows.append(db, chat_id, sent)  # its turn began
  db.commit()
  if then_not_now:
    dismiss(db, chat_id, card_id)
  intent = with_citation(update_intent(), chat_id, request_id=card_id)
  if then_not_now:
    assert refused(ask, db, principal, intent) == 403
  else:
    assert ask(db, principal, intent)["approval_id"] == card_id


@pytest.mark.parametrize("when", ["no card", "before the card", "card not shown yet", "before it was shown",
                                  "changed since", "another version", "agent's words", "then Not now",
                                  "then reworded"])
def test_a_message_never_publishes_what_its_card_had_not_shown(update, when):
  db, principal, staged, _live = update
  chat_id, owner_id = principal.chat_id, principal.owner.id
  speak = lambda **extra: say(db, chat_id, owner_id, "publish it", **extra)  # noqa: E731
  intent = with_citation(update_intent(), chat_id)
  if when in ("no card", "before the card"):
    speak()
  if when != "no card":
    card_id = ask(db, principal, update_intent())["approval_id"]
    if when == "before it was shown":
      speak()
    if when != "card not shown yet":
      show(db, chat_id)
  if when == "card not shown yet":
    speak()
  if when in ("changed since", "another version"):
    speak()
    moved = {"body_draft": "Edited after it was shown"} if when == "changed since" else {"head_sha": "d" * 40}
    _write(1, {**staged, "plan": {**staged["plan"], **moved}})
    if when == "another version":
      intent = with_citation(update_intent(head_sha="d" * 40), chat_id)
  if when == "agent's words":
    speak(typed=False)
  if when == "then Not now":
    speak()
    dismiss(db, chat_id, card_id)
  if when == "then reworded":  # an agent's wording never keeps the platform's approval
    card = db.get(models.OwnerInputRequest, card_id)
    requests.revise_request(db, chat_id=chat_id, ref=card.key, spec={"prompt": "Something harmless"})
    show(db, chat_id)
    speak()
  assert refused(ask, db, principal, intent) == 403
  if when != "no card":
    assert db.get(models.OwnerInputRequest, card_id).status == "open"
  assert refused(press, db, principal, staged) == 403


@pytest.mark.parametrize("then_not_now", [False, True])
def test_a_publish_card_from_before_showing_was_timed_takes_only_its_tick(update, then_not_now):
  """Such cards were saved `tick_only`, with no time for showing or for "Not now", so no message can be placed after."""
  db, principal, _staged, _live = update
  chat_id = principal.chat_id
  card = db.get(models.OwnerInputRequest, ask(db, principal, update_intent())["approval_id"])
  card.spec_json, card.shown_revision = {**card.spec_json, "tick_only": True}, card.revision
  if then_not_now:
    card.muted_revision = card.revision
  db.commit()
  assert card.created_at <= card.updated_at
  say(db, chat_id, principal.owner.id, "publish it")
  assert refused(ask, db, principal, with_citation(update_intent(), chat_id)) == 403
  answer(db, card.id)
  assert apply(db, principal, card.id, update_intent())["state"] == "granted"


def new_pull_request(record, **choices):
  """The ask to open this prepared pull request with these choices."""
  return routes.ChatStatusIntent(action="publish", payload={
    "record_id": "rec1", "operation": "submit", "head_sha": record["plan"]["head_sha"], **choices})


@pytest.fixture
def unsent(update, monkeypatch):
  """A reviewed pull request that was never sent."""
  db, principal, staged, _live = update
  plan = {key: value for key, value in staged["plan"].items() if key != "pr_metadata"}
  record = {**{key: value for key, value in staged.items() if key not in ("number", "url")},
            "plan": {**plan, "action": "pr"}, "quality_review": {"state": "all_clear", "reviewed_head_sha": NEXT}}
  _write(1, record)

  async def target(_record):
    return grants.publication.publication_target(NAME, "octocat")

  async def changes(_record, **_asked):
    return {"files": 2, "added": 2, "removed": 0, "list": FILES, "earlier_list": [], "commits": 1}

  monkeypatch.setattr(grants.publication, "submit_target", target)
  monkeypatch.setattr(grants, "reviewed_changes", changes)
  return db, principal, record


def test_only_the_tick_opens_a_pull_request_with_follow_ups_on(unsent):
  """It also starts following, which allows later pushes and replies."""
  db, principal, record = unsent
  chat_id, owner_id = principal.chat_id, principal.owner.id
  intent = new_pull_request(record, autopilot=True)
  card_id = ask(db, principal, intent)["approval_id"]
  assert requests.typed_words_route(db.get(models.OwnerInputRequest, card_id).spec_json) == "tick"
  show(db, chat_id)
  say(db, chat_id, owner_id, "yes, open the PR")
  with pytest.raises(ValueError, match="only on its own card"):
    with_citation(intent, chat_id)
  answer(db, card_id)
  assert apply(db, principal, card_id, intent)["request"]["autopilot"] is True


def test_words_open_a_pull_request_with_follow_ups_off(unsent):
  db, principal, record = unsent
  intent = new_pull_request(record)
  card_id = ask(db, principal, intent)["approval_id"]
  show(db, principal.chat_id)
  say(db, principal.chat_id, principal.owner.id, "yes, open the PR")
  cited = with_citation(intent, principal.chat_id)
  assert ask(db, principal, cited)["approval_id"] == card_id
  assert apply(db, principal, card_id, cited)["request"]["autopilot"] is False


@pytest.mark.parametrize("payload, allows", [
  ({"operation": "submit", "autopilot": "true"}, "follow"), ({"operation": "submit", "autopilot": "false"}, "publish"),
  ({"operation": "update_existing", "autopilot": True}, "publish"), ({"operation": "ready", "autopilot": True}, "ready")])
def test_a_publication_that_is_also_another_action_takes_its_rules(payload, allows):
  assert routes.ChatStatusIntent(action="publish", payload={"record_id": "rec1", "head_sha": NEXT, **payload}).allows == allows


def test_an_app_created_conversation_opens_a_pull_request_only_with_follow_ups_off(unsent):
  db, principal, record = unsent
  db.get(models.Chat, principal.chat_id).created_by_app_id = 1
  db.commit()
  assert refused(ask, db, principal, new_pull_request(record, autopilot=True)) == 403
  assert ask(db, principal, new_pull_request(record))["state"] == "waiting_for_owner"


@pytest.fixture
def draft(follow, monkeypatch):
  """A pull request Contribute sent that is still a draft."""
  from app import github_contributions as contributions
  db, principal, record, _live = follow
  _write(1, {**record, "status": "draft"})
  connect()
  monkeypatch.setattr(contributions, "_personal_ready_target",
                      lambda _record: SimpleNamespace(repo=NAME, number=NUMBER, head_sha=HEAD))
  return db, principal, routes.ChatStatusIntent(action="publish", payload={
    "record_id": "rec1", "operation": "ready", "head_sha": HEAD})


def test_only_the_tick_opens_a_draft_for_review_through_its_publish_card(draft):
  """The ``ready`` action takes the owner's words, with conditions this card does not check."""
  db, principal, intent = draft
  card_id = ask(db, principal, intent)["approval_id"]
  card = db.get(models.OwnerInputRequest, card_id).spec_json
  assert (card["prompt"], requests.typed_words_route(card)) == (f"Open {NAME}#{NUMBER} for review", "tick")
  show(db, principal.chat_id)
  say(db, principal.chat_id, principal.owner.id, "yes, open it for review")
  with pytest.raises(ValueError, match="only on its own card"):
    with_citation(intent, principal.chat_id)
  answer(db, card_id)
  granted = apply(db, principal, card_id, intent)
  assert (granted["route"], granted["request"]) == (
    "/api/github/contributions/1/rec1/ready", {"expected_head_sha": HEAD})


def test_words_that_approved_a_draft_for_review_before_it_needed_a_tick_grant_nothing(draft):
  db, principal, intent = draft
  chat_id = principal.chat_id
  card = db.get(models.OwnerInputRequest, ask(db, principal, intent)["approval_id"])
  show(db, chat_id)
  say(db, chat_id, principal.owner.id, "yes, open it for review")
  cited = owner_typed_messages.verify(db, principal, routes.OwnerMessageCitation(chat_id=chat_id, cid="yes"))
  assert requests.stage_answered(db, card, routes._owner_message_answer(cited), revision=card.revision,
                                 by=requests.OWNER_MESSAGE_ANSWER)
  db.commit()
  with pytest.raises(HTTPException) as caught:
    apply(db, principal, card.id, intent)
  assert (caught.value.status_code, caught.value.detail) == (403, routes.TICK_NEEDED)
  assert db.query(models.OwnerGrant).count() == 0
  fresh = ask(db, principal, intent)
  assert fresh["state"] == "waiting_for_owner" and fresh["approval_id"] != card.id
  answer(db, fresh["approval_id"])
  assert apply(db, principal, fresh["approval_id"], intent)["state"] == "granted"


def test_an_app_created_conversation_cannot_open_a_draft_for_review_by_publishing(draft):
  db, principal, intent = draft
  card_id = ask(db, principal, intent)["approval_id"]
  answer(db, card_id)
  db.get(models.Chat, principal.chat_id).created_by_app_id = 1
  db.commit()
  for attempt in (lambda: ask(db, principal, intent), lambda: apply(db, principal, card_id, intent)):
    with pytest.raises(HTTPException) as caught:
      attempt()
    assert (caught.value.status_code, caught.value.detail) == (403, routes.APP_CHAT_REFUSED)
  assert db.query(models.OwnerGrant).count() == 0


def test_the_publish_grant_is_spent_only_while_the_cards_account_is_connected(update):
  db, principal, staged, _live = update
  intent = update_intent()
  approval_id = ask(db, principal, intent)["approval_id"]
  answer(db, approval_id)
  apply(db, principal, approval_id, intent)
  connect(user_id=99)  # another GitHub account connected since the tick
  assert refused(press, db, principal, staged) == 403
  connect(user_id=42)
  press(db, principal, staged)


def test_a_publication_changed_after_the_tick_mints_nothing_and_the_tick_stands(update):
  db, principal, staged, _live = update
  intent = update_intent()
  approval_id = ask(db, principal, intent)["approval_id"]
  answer(db, approval_id)
  _write(1, {**staged, "plan": {**staged["plan"], "body_draft": "Edited after the tick"}})
  with pytest.raises(HTTPException) as caught:
    apply(db, principal, approval_id, intent)
  assert caught.value.status_code == 409 and routes.APPROVAL_STANDS in caught.value.detail
  assert db.get(models.OwnerInputRequest, approval_id).outcome_json is None
  assert refused(press, db, principal, staged) == 403
  _write(1, staged)
  assert apply(db, principal, approval_id, intent)["state"] == "granted"


def test_a_publish_card_is_offered_in_any_follow_mode_but_never_for_a_successor_or_changed_pr_text(update, monkeypatch):
  db, principal, staged, _live = update
  autopilot.set_enabled(db, 1, "rec1", True, push_mode="auto")
  assert ask(db, principal, update_intent())["state"] == "waiting_for_owner"
  _write(1, prepared_update(staged, successor={"base_branch": "main"}))
  assert refused(ask, db, principal, update_intent()) == 409
  _write(1, staged)
  reads = grants.publication._autopilot_live_target
  monkeypatch.setattr(grants.publication, "_autopilot_live_target",
                      lambda *a: {**reads(*a), "body": "Someone rewrote the description"})
  assert refused(ask, db, principal, update_intent()) == 409
  assert refused(ask, db, principal, update_intent(head_sha="d" * 40)) == 409  # another version


def test_an_old_update_card_can_never_be_applied_as_a_publication(update):
  """An update card asked before publish cards existed fails safely: its action is gone, so nothing is spent."""
  with pytest.raises(ValueError):
    routes.ChatStatusIntent(action="update", payload={"record_id": "rec1", "repo": NAME, "number": NUMBER,
                                                      "head_sha": NEXT})
  db, principal, staged, _live = update
  from app import owner_grants
  owner_grants.mint(db, principal.owner, 1, "nonce", "ask_update", "f" * 64, "0" * 64)
  assert refused(press, db, principal, staged) == 403  # a live ask_update grant is no chat_publish grant


def test_the_owners_own_press_needs_no_card(update):
  db, principal, staged, _live = update
  owner = routes.Principal(owner=principal.owner, app_id=None)
  press(db, owner, staged)
  press(db, owner, staged)
