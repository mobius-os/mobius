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


def start_private_reviewer(db, row, parent, body, monkeypatch, run_id="fresh-review-run"):
  """Start the server-registered reviewer for ``body``'s head and return its delegation."""
  from app import delegations
  async def fake_start(db, child, prompt, **_):
    if not db.query(models.ChatRun.id).filter_by(chat_id=child.child_chat_id).first():
      db.add(models.ChatRun(id=f"{run_id}-{child.id[:8]}", chat_id=child.child_chat_id, status="running"))
      db.commit()
    return True
  monkeypatch.setattr(delegations, "ensure_delegation_started", fake_start)
  started = asyncio.run(routes.start_independent_reviewer(1, row.id,
    routes.PullIdentity(**{**body.model_dump(), "head_sha": body.head_sha}), db, parent))
  return db.get(models.Delegation, started["delegation"]["id"])


def report_clear(db, row, parent, child, head, base, monkeypatch):
  monkeypatch.setattr(reviews, "current_pull", lambda *_: ({}, {}))
  monkeypatch.setattr(reviews, "moved_base_tip", lambda *_: None)
  run = db.query(models.ChatRun).filter_by(chat_id=child.child_chat_id).first()
  reviewer = Principal(owner=parent.owner, app_id=None, chat_id=child.child_chat_id,
                       run_id=run.id, delegation_id=child.id)
  evidence = routes.IndependentReviewOutcome(**{**ITEM, "head_sha": head, "base_sha": base}, state="all_clear",
    summary="Full diff reviewed", scope=sorted(routes.SCOPE), tests="Focused tests passed",
    tests_passed=True, reviewed_base_sha=base)
  return asyncio.run(routes.independent_review(1, row.id, evidence, db, reviewer))["independent_receipt_id"]


def test_private_receipt_is_never_action_evidence_even_once_its_head_becomes_the_target(setup, monkeypatch):
  db, row, parent, body = take_up(setup, monkeypatch)
  asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  private_child = start_private_reviewer(db, row, parent, body, monkeypatch)
  receipt_id = report_clear(db, row, parent, private_child, NEW_HEAD, NEW_BASE, monkeypatch)
  saved = row.outcomes_json[reviews.key(ITEM)]
  assert saved["reviewer_steps"][-1]["purpose"] == reviews.PRIVATE_REVIEW
  assert saved["independent_reviews"][-1]["purpose"] == reviews.PRIVATE_REVIEW
  # The exact privately reviewed head and base later become the confirmed successor.
  reviews.save_outcome(db, row, reviews.key(ITEM), {**saved, "state": "reviewing", "head_sha": NEW_HEAD,
    "repair_attempts": [{"id": "repair-1", "from_sha": ITEM["head_sha"], "head_sha": NEW_HEAD,
                         "base_sha": NEW_BASE, "state": "pushed"}],
    "successor": {"head_sha": NEW_HEAD, "base_sha": NEW_BASE}})
  target = reviews.effective_target(row, row.targets_json[0])
  assert (target["head_sha"], target["base_sha"]) == (NEW_HEAD, NEW_BASE)
  claim = routes.ReviewOutcome(**body.model_dump(), state="all_clear", summary="Ready",
    scope=sorted(routes.SCOPE), tests="Focused tests passed", tests_passed=True,
    reviewed_base_sha=NEW_BASE, independent_receipt_id=receipt_id)
  with pytest.raises(HTTPException) as refused:
    reviews.require_independent_clear(row, target, claim)
  assert refused.value.status_code == 422
  # The fresh action review gets its own reviewer, not the private one again.
  action_child = start_private_reviewer(db, row, parent, body, monkeypatch, run_id="action-review-run")
  assert action_child.id != private_child.id
  assert "purpose" not in row.outcomes_json[reviews.key(ITEM)]["reviewer_steps"][-1]


def test_a_live_private_reviewer_holds_the_pr_until_it_reports(setup, monkeypatch):
  db, row, parent, body = take_up(setup, monkeypatch)
  asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  assert routes._pr_job(db, row.owner_id, ITEM["repo"], ITEM["number"]) is None  # needs_you holds nothing
  child = start_private_reviewer(db, row, parent, body, monkeypatch)
  monkeypatch.setattr(routes, "_has_next_move", lambda *_: True)
  assert row.outcomes_json[reviews.key(ITEM)]["state"] == "needs_you"
  assert routes._pr_job(db, row.owner_id, ITEM["repo"], ITEM["number"]) == {"state": "running", "run_id": row.id}
  # A reviewer that died with nothing left to move the chat holds nothing.
  monkeypatch.setattr(routes, "_has_next_move", lambda *_: False)
  assert routes._pr_job(db, row.owner_id, ITEM["repo"], ITEM["number"])["state"] == "stalled"
  monkeypatch.setattr(routes, "_has_next_move", lambda *_: True)
  report_clear(db, row, parent, child, NEW_HEAD, NEW_BASE, monkeypatch)
  assert routes._pr_job(db, row.owner_id, ITEM["repo"], ITEM["number"]) is None
  assert row.outcomes_json[reviews.key(ITEM)]["state"] == "needs_you"


def test_a_private_reviewer_is_refused_while_another_agent_holds_the_pr(setup, monkeypatch):
  db, row, parent, body = take_up(setup, monkeypatch)
  asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  monkeypatch.setattr(routes, "_pr_job", lambda *_a, **_k: {"state": "running", "run_id": "other-run"})
  with pytest.raises(HTTPException) as refused:
    start_private_reviewer(db, row, parent, body, monkeypatch)
  assert (refused.value.status_code, refused.value.detail) == (409, "An agent is already working on this PR.")
  assert "reviewer_steps" not in row.outcomes_json[reviews.key(ITEM)]


def test_reviewers_again_repins_a_private_review_to_the_moved_base(setup, monkeypatch):
  db, row, parent, body = take_up(setup, monkeypatch)
  asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  first = start_private_reviewer(db, row, parent, body, monkeypatch)
  moved = "f" * 40
  monkeypatch.setattr(reviews, "base_head", lambda *_: moved)
  second = start_private_reviewer(db, row, parent, body, monkeypatch, run_id="repinned-review-run")
  saved = row.outcomes_json[reviews.key(ITEM)]
  assert second.id != first.id
  assert saved["review_only_revision"] == {"head_sha": NEW_HEAD, "base_sha": moved}
  assert saved["review_only_history"] == [{"head_sha": NEW_HEAD, "base_sha": NEW_BASE}]
  assert saved["reviewer_steps"][-1]["base_sha"] == moved
  assert report_clear(db, row, parent, second, NEW_HEAD, moved, monkeypatch)
  assert reviews.effective_target(row, row.targets_json[0])["head_sha"] == ITEM["head_sha"]


def test_a_proved_queue_exit_lets_private_review_start_but_keeps_the_public_fence(setup, monkeypatch):
  db, row, parent, body = take_up(setup, monkeypatch)
  removal = {"queue_entry_id": "entry-1", "head_sha": ITEM["head_sha"], "added_event_id": "added-1",
             "enqueued_at": "2026-12-01T00:00:00Z", "removed_event_id": "removed-1",
             "removed_at": "2026-12-01T00:05:00Z"}
  previous = row.outcomes_json[reviews.key(ITEM)]
  reviews.save_outcome(db, row, reviews.key(ITEM), {**previous, "merge_attempted": True,
    "queue_entry_id": "entry-1", "queue_removal": removal,
    "merge_attempts": [{"head_sha": ITEM["head_sha"], "merge_attempted": True, "queue_removal": removal}]})
  asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  start_private_reviewer(db, row, parent, body, monkeypatch)
  saved = row.outcomes_json[reviews.key(ITEM)]
  assert saved["review_only_revision"]["head_sha"] == NEW_HEAD and saved["reviewer_steps"]
  assert saved["queue_removal"] == removal and reviews.merge_pending(saved)  # the old head stays fenced


def test_a_removal_of_another_head_does_not_unfence_private_review(setup, monkeypatch):
  db, row, parent, body = take_up(setup, monkeypatch)
  previous = row.outcomes_json[reviews.key(ITEM)]
  reviews.save_outcome(db, row, reviews.key(ITEM), {**previous, "merge_attempted": True,
    "queue_removal": {"head_sha": "e" * 40, "dispatch_window_closed": True}})
  with pytest.raises(HTTPException) as refused:
    asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  assert refused.value.status_code == 409


def test_a_metadata_only_outcome_still_reads_as_reviewing(setup, monkeypatch):
  db, row, parent = takeover(setup, monkeypatch)
  monkeypatch.setattr(reviews, "moved_pull", lambda *_: ({}, {**PULL, "head": {"sha": NEW_HEAD}}))
  monkeypatch.setattr(reviews, "base_head", lambda *_: NEW_BASE)
  body = routes.SelectedPR(**{**ITEM, "head_sha": NEW_HEAD, "base_sha": NEW_BASE})
  result = asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  assert "state" not in row.outcomes_json[reviews.key(ITEM)]
  item = result["run"]["items"][0]
  assert item["state"] == "reviewing" and result["run"]["state"] == "reviewing"


def test_review_only_history_is_bounded(setup, monkeypatch):
  db, row, parent, body = take_up(setup, monkeypatch)
  heads = [f"{index + 1:040x}" for index in range(reviews.REVIEW_ONLY_HISTORY_MAX + 3)]
  for head in heads:
    monkeypatch.setattr(reviews, "moved_pull", lambda *_, head=head: ({}, {**PULL, "head": {"sha": head}}))
    asyncio.run(routes.take_up_review_only_revision(1, row.id,
      routes.SelectedPR(**{**body.model_dump(), "head_sha": head}), db, parent))
  saved = row.outcomes_json[reviews.key(ITEM)]
  assert saved["review_only_revision"]["head_sha"] == heads[-1]
  assert len(saved["review_only_history"]) == reviews.REVIEW_ONLY_HISTORY_MAX
  assert saved["review_only_history"][-1]["head_sha"] == heads[-2]


def test_standing_grant_evidence_never_takes_a_private_receipt():
  """The standing approval's merge and repair-push proofs skip private receipts like the all-clear does."""
  from app import standing_pull_grants as grants
  target = {**ITEM, "head_sha": NEW_HEAD, "base_sha": NEW_BASE}
  private = {"id": "private-receipt", "head_sha": NEW_HEAD, "base_sha": NEW_BASE, "state": "all_clear",
             "tests_passed": True, "delegation_id": "private-reviewer", "purpose": reviews.PRIVATE_REVIEW}
  item = {"state": "all_clear", "head_sha": NEW_HEAD, "independent_receipt_id": "private-receipt",
          "independent_reviews": [private]}
  attempt = {"id": "repair-1", "from_sha": NEW_HEAD, "head_sha": "e" * 40, "tests_passed": True}
  with pytest.raises(HTTPException) as refused:
    grants.all_clear_receipt(item, target)
  assert refused.value.detail == grants.NOT_REVIEWED
  with pytest.raises(HTTPException) as refused:
    grants.repair_evidence(item, target, attempt)
  assert refused.value.detail == grants.NOT_REVIEWED_PREDECESSOR
  action = {**private, "id": "action-receipt", "delegation_id": "action-reviewer"}
  action.pop("purpose")
  item = {**item, "independent_receipt_id": "action-receipt", "independent_reviews": [action, private]}
  assert grants.all_clear_receipt(item, target)["id"] == "action-receipt"
  assert grants.repair_evidence(item, target, attempt)["independent_receipt_id"] == "action-receipt"
