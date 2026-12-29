"""Chat approval cards for following a sent pull request and for an ask-before-push update.

Each card is platform-written, pins the exact record, version and account, and
is spent once from a live top-level owner conversation. Neither apply writes to
GitHub: Follow writes the follow-up grant the owner's own Follow writes, and an
update card mints the one grant update-existing accepts in place of the owner's
own Update PR press.
"""
import asyncio

import pytest
from fastapi import HTTPException

from app import contribution_autopilot as autopilot
from app import models, owner_input_requests as requests
from app.routes import contribution_owner_grants as grants
from app.routes import contribution_reviews as routes
from tests.test_chat_approved_review_actions import CONTRIBUTE_MANIFEST, answer, ask, apply, refused
from tests.test_contribution_follow import HEAD, MOVED_HEAD, _sent_record, _write, live_pull  # noqa: F401
from tests.test_contribution_review_runs import setup  # noqa: F401
from tests.test_contribution_direct_merge import NAME, NUMBER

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
  assert card["context"] == ("Reviewed fix\n"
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


def test_only_the_card_approves_follow_or_an_update_never_a_cited_message():
  payloads = {"follow": {"record_id": "rec1", "repo": NAME, "number": NUMBER, "head_sha": HEAD, "push_mode": "ask"},
              "update": {"record_id": "rec1", "repo": NAME, "number": NUMBER, "head_sha": HEAD}}
  for action, payload in payloads.items():
    with pytest.raises(ValueError, match="only on its own card"):
      routes.ChatStatusIntent(action=action, payload=payload, owner_message=CITED)


def test_an_app_created_conversation_cannot_ask_to_follow(follow):
  db, principal, _record, _live = follow
  db.query(models.Chat).filter_by(id=principal.chat_id).update({"created_by_app_id": 1})
  db.commit()
  assert refused(ask, db, principal, follow_intent()) == 403
  assert grant_row(db) is None


# -- Ask-before-push update -------------------------------------------------------

NEXT = "c" * 40


def prepared_update(record, **plan):
  """The update a round prepared for the owner, with the PR text it was reviewed against (the live title and body)."""
  return {**record, "status": "prepared", "plan": {
    **record["plan"], "action": "pr_update", "head_sha": NEXT, "base_sha": "e" * 40,
    "title": "A better change", "body_draft": "New body", "diff_stat": "1 file changed, 2 insertions(+)",
    "pr_metadata": {"old_title": "A change", "old_body": "Body"}, **plan}}


@pytest.fixture
def update(follow):
  db, principal, record, live = follow
  autopilot.stamp_grant(db, 1, "rec1", push_mode="ask", **grants.publication._autopilot_grant_fields(record))
  staged = prepared_update(record)
  _write(1, staged)
  return db, principal, staged, live


def update_intent(**changes):
  return routes.ChatStatusIntent(action="update", payload={
    "record_id": "rec1", "repo": NAME, "number": NUMBER, "head_sha": NEXT, **changes})


def press(db, principal, record):
  """update-existing's ask-mode guard, for this caller and the exact record it confirms."""
  from app.github_contributions import PUBLICATION_APPROVAL_FIELDS
  body = grants.publication.ContributionUpdateBody(
    expected_record={key: record.get(key) for key in PUBLICATION_APPROVAL_FIELDS})
  asyncio.run(grants.publication._require_owner_press_in_ask_mode(
    grant_row(db), principal, db=db, app_id=1, record_id="rec1", body=body))


def test_update_card_quotes_the_new_text_and_lets_this_chat_send_that_update_once(update):
  db, principal, staged, _live = update
  intent = update_intent()
  approval_id = ask(db, principal, intent)["approval_id"]
  card = db.get(models.OwnerInputRequest, approval_id).spec_json
  assert card["prompt"] == f"Update {NAME}#{NUMBER} on GitHub"
  assert card["context"] == ("A change\n"
                             "Pushes: version ccccccc to octocat/project, branch fix/x\n"
                             "Title, exactly as posted: A better change\n"
                             "Description, exactly as posted: New body")
  assert requests.shown_whole(card) and card["changes"] == {"files": 1, "added": 2, "removed": 0}
  assert requests.typed_words_route(card) == "tick"  # words typed on it never publish
  # update-existing refuses this conversation's agent until the owner ticks.
  assert refused(press, db, principal, staged) == 403
  answer(db, approval_id)
  result = apply(db, principal, approval_id, intent)
  assert result["state"] == "granted" and "/update-existing" in result["next"]
  assert result["expected_record"]["plan"]["head_sha"] == NEXT
  assert refused(apply, db, principal, approval_id, intent) == 409  # spent
  # Another record, another conversation or a helper never spends it; this conversation spends it once.
  assert refused(press, db, principal, {**staged, "title": "Something else"}) == 403
  for other in (routes.Principal(owner=principal.owner, app_id=None, chat_id="other-chat", run_id="other-run"),
                routes.Principal(owner=principal.owner, app_id=None, chat_id=principal.chat_id,
                                 run_id=principal.run_id, delegation_id="child")):
    assert refused(press, db, other, staged) == 403
  press(db, principal, staged)
  assert refused(press, db, principal, staged) == 403


def test_the_update_grant_is_spent_only_while_the_cards_account_is_connected(update, monkeypatch):
  from app import contribution_review_runs as reviews
  db, principal, staged, _live = update
  intent = update_intent()
  approval_id = ask(db, principal, intent)["approval_id"]
  answer(db, approval_id)
  apply(db, principal, approval_id, intent)
  # Another GitHub account connected since the tick: update-existing refuses this conversation's agent.
  monkeypatch.setattr(reviews, "read", lambda *args: {"id": 99})
  assert refused(press, db, principal, staged) == 403
  monkeypatch.setattr(reviews, "read", lambda *args: {"id": 42})
  press(db, principal, staged)


def test_an_update_changed_after_the_tick_mints_nothing_and_the_tick_stands(update):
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


def test_no_update_card_outside_ask_mode_for_a_successor_or_for_changed_pr_text(update, monkeypatch):
  db, principal, staged, live = update
  autopilot.set_enabled(db, 1, "rec1", True, push_mode="auto")
  assert refused(ask, db, principal, update_intent()) == 409
  autopilot.set_enabled(db, 1, "rec1", True, push_mode="ask")
  _write(1, prepared_update(staged, successor={"base_branch": "main"}))
  assert refused(ask, db, principal, update_intent()) == 409
  _write(1, staged)
  reads = grants.publication._autopilot_live_target
  monkeypatch.setattr(grants.publication, "_autopilot_live_target",
                      lambda *a: {**reads(*a), "body": "Someone rewrote the description"})
  assert refused(ask, db, principal, update_intent()) == 409
  assert not db.query(models.OwnerInputRequest).count()


def test_the_owners_own_press_needs_no_card(update):
  db, principal, staged, _live = update
  press(db, routes.Principal(owner=principal.owner, app_id=None), staged)
