"""An owning review may privately inspect changed PR bytes without inheriting action authority."""

import asyncio

import pytest
from fastapi import HTTPException

from app import contribution_review_runs as reviews, models
from app.deps import Principal
from app.routes import contribution_reviews as routes
from tests.test_contribution_review_runs import setup, ITEM, BASE, PULL  # noqa: F401 (fixture)
from tests.test_contribution_review_workflows import takeover


NEW_HEAD = "c" * 40
NEW_BASE = "d" * 40


def take_up(setup, monkeypatch):
  db, row, parent = takeover(setup, monkeypatch)
  reviews.save_outcome(db, row, reviews.key(ITEM), {
    "state": "needs_you", "head_sha": ITEM["head_sha"],
    "summary": "Historical blocking findings", "independent_reviews": [{
      "id": "old-verdict", "head_sha": ITEM["head_sha"], "base_sha": BASE,
      "state": "needs_you", "summary": "Old finding", "review_run_id": "old-run",
      "delegation_id": "old-reviewer"}]})
  monkeypatch.setattr(reviews, "moved_pull", lambda *_: ({}, {**PULL, "head": {"sha": NEW_HEAD}}))
  monkeypatch.setattr(reviews, "base_head", lambda *_: NEW_BASE)
  body = routes.SelectedPR(**{**ITEM, "head_sha": NEW_HEAD, "base_sha": NEW_BASE})
  return db, row, parent, body


def test_review_only_revision_preserves_findings_and_action_target(setup, monkeypatch):
  db, row, parent, body = take_up(setup, monkeypatch)
  before = row.outcomes_json[reviews.key(ITEM)]
  result = asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  saved = row.outcomes_json[reviews.key(ITEM)]
  assert saved["summary"] == before["summary"]
  assert saved["independent_reviews"] == before["independent_reviews"]
  assert saved["state"] == "needs_you"
  assert result["run"]["items"][0]["review_only_revision"] == {
    "head_sha": NEW_HEAD, "base_sha": NEW_BASE}
  assert reviews.effective_target(row, row.targets_json[0])["head_sha"] == ITEM["head_sha"]
  assert routes._private_review_target(row, body)["head_sha"] == NEW_HEAD
  with pytest.raises(HTTPException):
    routes._target(row, body)  # all public-action endpoints still refuse it
  assert asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))["run"]["items"][0]["review_only_history"] == []


def test_review_only_revision_requires_current_exact_identity(setup, monkeypatch):
  db, row, parent, body = take_up(setup, monkeypatch)
  for changes in ({"head_sha": "e" * 40}, {"base_sha": "e" * 40}, {"base_ref": "other"}):
    with pytest.raises(HTTPException) as error:
      asyncio.run(routes.take_up_review_only_revision(1, row.id,
        routes.SelectedPR(**{**body.model_dump(), **changes}), db, parent))
    assert error.value.status_code == 409
  assert row.outcomes_json[reviews.key(ITEM)]["summary"] == "Historical blocking findings"
  assert "review_only_revision" not in row.outcomes_json[reviews.key(ITEM)]


@pytest.mark.parametrize("pending", [
  {"ready_attempt": {"state": "unknown"}},
  {"public_review": {"state": "unknown"}},
  {"verdict_proposal": {"state": "posting"}},
  {"repair_attempts": [{"state": "push_unknown"}]},
  {"merge_attempted": True},
])
def test_review_only_revision_keeps_public_unknown_fence(setup, monkeypatch, pending):
  db, row, parent, body = take_up(setup, monkeypatch)
  reviews.save_outcome(db, row, reviews.key(ITEM), {
    **row.outcomes_json[reviews.key(ITEM)], **pending})
  with pytest.raises(HTTPException) as error:
    asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  assert error.value.status_code == 409
  assert all(row.outcomes_json[reviews.key(ITEM)][key] == value for key, value in pending.items())


def test_fresh_independent_reviewer_only_updates_selected_item(setup, monkeypatch):
  from app import delegations
  db, row, parent, body = take_up(setup, monkeypatch)
  sibling = {**row.targets_json[0], "number": 8, "pr_id": "PR_8"}
  row.targets_json = [*row.targets_json, sibling]
  db.commit()
  reviews.save_outcome(db, row, reviews.key(sibling), {"state": "needs_you", "summary": "Sibling finding"})
  asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  async def fake_start(db, child, prompt, **_):
    assert NEW_HEAD in prompt and NEW_BASE in prompt
    db.add(models.ChatRun(id="fresh-review-run", chat_id=child.child_chat_id, status="running"))
    db.commit()
    return True
  monkeypatch.setattr(delegations, "ensure_delegation_started", fake_start)
  started = asyncio.run(routes.start_independent_reviewer(1, row.id,
    routes.PullIdentity(**body.model_dump()), db, parent))
  child = db.get(models.Delegation, started["delegation"]["id"])
  assert row.outcomes_json[reviews.key(ITEM)]["state"] == "needs_you"
  assert row.outcomes_json[reviews.key(sibling)] == {"state": "needs_you", "summary": "Sibling finding"}
  monkeypatch.setattr(reviews, "current_pull", lambda *_: ({}, {}))
  reviewer = Principal(owner=parent.owner, app_id=None, chat_id=child.child_chat_id,
                       run_id="fresh-review-run", delegation_id=child.id)
  evidence = routes.IndependentReviewOutcome(**body.model_dump(), state="all_clear",
    summary="Fresh full diff reviewed", scope=sorted(routes.SCOPE),
    tests="Focused tests passed", tests_passed=True, reviewed_base_sha=NEW_BASE)
  receipt = asyncio.run(routes.independent_review(1, row.id, evidence, db, reviewer))
  assert receipt["independent_receipt_id"]
  assert row.outcomes_json[reviews.key(ITEM)]["independent_reviews"][-1]["head_sha"] == NEW_HEAD
  assert row.outcomes_json[reviews.key(ITEM)]["independent_reviews"][0]["id"] == "old-verdict"
  assert row.outcomes_json[reviews.key(sibling)] == {"state": "needs_you", "summary": "Sibling finding"}
  assert reviews.effective_target(row, row.targets_json[0])["head_sha"] == ITEM["head_sha"]
  # The owning chat cannot turn that private receipt into the item's all-clear.
  claim = routes.ReviewOutcome(**body.model_dump(), state="all_clear", summary="Ready",
    scope=sorted(routes.SCOPE), tests="Focused tests passed", tests_passed=True,
    reviewed_base_sha=NEW_BASE, independent_receipt_id=receipt["independent_receipt_id"])
  with pytest.raises(HTTPException) as refused:
    asyncio.run(routes.report_outcome(1, row.id, claim, db, parent))
  assert refused.value.status_code == 409
  # Nor can it stand in for an independent review of the selected head.
  selected = claim.model_copy(update={"head_sha": ITEM["head_sha"], "reviewed_base_sha": BASE})
  with pytest.raises(HTTPException) as refused:
    asyncio.run(routes.report_outcome(1, row.id, selected, db, parent))
  assert refused.value.status_code == 422
  assert row.outcomes_json[reviews.key(ITEM)]["state"] == "needs_you"


def test_a_stop_during_the_github_reads_refuses_the_take_up(setup, monkeypatch):
  db, row, parent, body = take_up(setup, monkeypatch)
  def stopped_meanwhile(*_):
    reviews.save_outcome(db, row, routes.REVIEW_STOP_KEY, {"state": "requested"})
    return {}, {**PULL, "head": {"sha": NEW_HEAD}}
  monkeypatch.setattr(reviews, "moved_pull", stopped_meanwhile)
  with pytest.raises(HTTPException) as error:
    asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  assert error.value.status_code == 409
  assert "review_only_revision" not in row.outcomes_json[reviews.key(ITEM)]


def test_review_only_revision_belongs_to_a_scoped_review(setup, monkeypatch):
  db, row, parent, body = take_up(setup, monkeypatch)
  row.mode = "review"
  db.commit()
  with pytest.raises(HTTPException) as error:
    asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  assert error.value.status_code == 403
