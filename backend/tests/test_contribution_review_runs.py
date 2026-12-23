"""Exact selected heads, private reviews and guarded public merge receipts."""
from app import chat_writer
from app.chat_writer import create_chat
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import contribution_review_merge_actions as merge_actions
from app import contribution_review_runs as domain, contribution_review_public as public, models
from app.contribution_review_effects import DispatchResult
from app.contribution_errors import ContributionSubmitError
from app.database import SessionLocal
from app.deps import Principal
from app.routes import contribution_reviews as routes

SHA = "a" * 40
BASE = "b" * 40
ITEM = {"repo": "example/project", "number": 7, "head_sha": SHA,
        "base_ref": "main", "base_sha": BASE}
TARGET = {**ITEM, "repo_id": 1, "pr_id": "PR_7", "base_ref": "main",
          "base_sha": BASE, "title": "A change", "url": "https://github.com/example/project/pull/7"}
# The connected account maintains the repository: it may merge, and take over someone else's PR.
REPO = {"id": 1, "full_name": ITEM["repo"], "permissions": {"push": True, "maintain": True},
        "allow_squash_merge": True}
PULL = {"node_id": "PR_7", "state": "open", "head": {"sha": SHA},
        "base": {"ref": "main", "sha": BASE}, "title": "A change", "html_url": TARGET["url"]}
REF = {"object": {"sha": BASE}}
# Someone other than the author approved the selected head: the PR machine's merge guard.
APPROVAL = {"state": "APPROVED", "author": {"login": "sam", "__typename": "User"}, "commit": {"oid": SHA}}
CHECKS = {"headRefOid": SHA, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
          "reviewDecision": "APPROVED", "isMergeQueueEnabled": False,
          "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
          "latestOpinionatedReviews": {"nodes": [APPROVAL]}, "viewerLatestReview": None}


@pytest.fixture
def setup(fresh_db, monkeypatch):
  db = SessionLocal()
  owner = models.Owner(username="review-owner", hashed_password="unused")
  db.add(owner)
  db.flush()
  chat = create_chat(id="review-chat", title="Review")
  db.add(chat)
  db.add(models.App(id=1, name="Contribute", slug="contribute", source_dir="test-contribute", github_access=True, token_nonce="nonce"))
  db.add(models.ChatRun(id="physical-run", chat_id=chat.id, status="running"))
  db.commit()
  row = models.ContributionReviewRun(id="batch", app_id=1, owner_id=owner.id,
    request_id="request-1", mode="review_merge", targets_json=[TARGET],
    outcomes_json={}, chat_id=chat.id, github_actor_id="42", app_nonce="nonce")
  db.add(row)
  db.commit()
  principal = Principal(owner=owner, app_id=None, chat_id=chat.id, run_id="physical-run")
  monkeypatch.setattr(routes, "_validate_submit_app", lambda *args: "nonce")
  monkeypatch.setattr(domain, "read", lambda *args: {"id": 42})
  monkeypatch.setattr(domain, "current_pull", lambda *args: (REPO, PULL))
  monkeypatch.setattr(domain, "assert_current_base", lambda *args: None)
  monkeypatch.setattr(domain, "moved_base_tip", lambda *args: None)
  monkeypatch.setattr(domain, "pull_checks", lambda *args: CHECKS)
  # GitHub accepts the one comment that announces a takeover of someone else's PR.
  monkeypatch.setattr(public, "post_issue_comment", lambda *args: DispatchResult.confirmed({"id": 1}))
  yield db, row, principal
  db.close()


# Review and merge only merges after the owner's own Approve: new runs propose verdicts.
VERDICTS = {"post_review": True, "propose_verdict": True}


def settle_fixture_review(db, row):
  """The fixture run finished its own review of the PR, so its agent no longer holds it."""
  domain.save_outcome(db, row, domain.key(ITEM), {"state": "needs_you", "head_sha": SHA,
                                                  "summary": "Findings reported to the owner"})


def report(setup, **changes):
  db, row, principal = setup
  data = {**ITEM, "state": "all_clear", "summary": "Full diff reviewed",
          "scope": sorted(routes.SCOPE), "tests": "Focused tests passed", **changes}
  return asyncio.run(routes.report_outcome(1, row.id, routes.ReviewOutcome(**data), db, principal))


def test_review_only_never_merges_even_own_pr(setup, monkeypatch):
  db, row, _ = setup
  row.mode = "review"
  db.commit()
  monkeypatch.setattr(domain, "perform_merge", lambda *a: pytest.fail("public write"))
  assert report(setup)["run"]["items"][0]["state"] == "all_clear"


def test_exact_clear_head_merges_once_and_replay_is_read_only(setup, monkeypatch):
  calls = []
  monkeypatch.setattr(domain, "perform_merge", lambda *args: calls.append(args[2]) or {"merged": True, "sha": "landed"})
  assert report(setup)["run"]["items"][0]["state"] == "merged"
  report(setup)
  assert calls == [TARGET]


@pytest.mark.parametrize("queued", [False, True])
def test_a_cancelled_report_holds_the_transition_lock_through_the_merge(
  setup, monkeypatch, queued,
):
  """The merge or enqueue thread ends under the lock before the cancel lands."""
  from app import chat_queue
  from tests.cancel_helpers import BlockedWorker, cancel_while_worker_blocked

  db, row, principal = setup
  monkeypatch.setattr(
    domain, "pull_checks", lambda *args: {**CHECKS, "isMergeQueueEnabled": queued},
  )
  worker = BlockedWorker(
    (lambda: {"id": "queue-1"}) if queued else (lambda: {"merged": True, "sha": "landed"}),
  )
  monkeypatch.setattr(domain, "enqueue" if queued else "perform_merge", worker)
  data = {**ITEM, "state": "all_clear", "summary": "Full diff reviewed",
          "scope": sorted(routes.SCOPE), "tests": "Focused tests passed"}

  transition = chat_queue.get_transition_lock(f"review-outcome:{row.id}")
  outcome = asyncio.run(cancel_while_worker_blocked(
    SimpleNamespace(locked=transition._lock.locked),
    lambda: routes.report_outcome(1, row.id, routes.ReviewOutcome(**data), db, principal),
    worker,
  ))

  assert isinstance(outcome, asyncio.CancelledError), repr(outcome)
  db.refresh(row)
  # The armed attempt stays durable, so the next report reconciles, never replays.
  assert row.outcomes_json[domain.key(ITEM)]["merge_attempted"] is True


def test_foreign_chat_cannot_report_or_consume_grant(setup):
  setup[2].chat_id = "someone-else"
  with pytest.raises(HTTPException) as error:
    report(setup)
  assert error.value.status_code == 403


def test_child_cannot_consume_parent_grant(setup):
  setup[2].delegation_id = "child"
  with pytest.raises(HTTPException) as error:
    report(setup)
  assert error.value.status_code == 403


def test_changed_selected_head_is_never_approved(setup):
  with pytest.raises(HTTPException) as error:
    report(setup, head_sha="c" * 40)
  assert error.value.status_code == 409


def test_all_clear_requires_full_rubric_and_test_evidence(setup):
  with pytest.raises(HTTPException) as error:
    report(setup, scope=["tests"])
  assert error.value.status_code == 422


def test_unsafe_item_stops_without_public_action(setup, monkeypatch):
  monkeypatch.setattr(domain, "perform_merge", lambda *a: pytest.fail("public write"))
  assert report(setup, state="needs_you", summary="Unclear data migration")["run"]["state"] == "needs_you"


def test_lost_merge_receipt_is_not_replayed(setup, monkeypatch):
  calls = []
  def lose(*args):
    calls.append(1)
    raise TimeoutError()
  monkeypatch.setattr(domain, "perform_merge", lose)
  assert report(setup)["run"]["items"][0]["state"] == "merge_unknown"
  assert report(setup)["run"]["items"][0]["state"] == "merge_unknown"
  assert calls == [1]


def test_merge_failure_summary_keeps_safe_github_diagnostic():
  summary = domain.merge_failure_summary(ContributionSubmitError(
    "gh: HTTP 422: merge blocked token=should-not-appear"
  ))
  assert "HTTP 422" in summary
  assert "should-not-appear" not in summary
  assert "[redacted]" in summary


def test_merge_failure_summary_keeps_untrusted_exception_generic():
  assert domain.merge_failure_summary(TimeoutError("internal socket detail")) == (
    "GitHub did not confirm the merge or queue request. Reconcile it before any new action."
  )


def test_explicit_http_422_rejection_disarms_exact_merge_claim(setup, monkeypatch):
  def lose(*args):
    raise ContributionSubmitError("gh: HTTP 422: merge blocked")
  monkeypatch.setattr(domain, "perform_merge", lose)
  item = report(setup)["run"]["items"][0]
  assert item["state"] == "needs_you"
  assert item["merge_attempted"] is False
  assert "HTTP 422" in item["summary"]


def test_lost_merge_receipt_reconciles_exact_merged_head(setup, monkeypatch):
  db, row, _ = setup
  domain.save_outcome(db, row, domain.key(ITEM), {"state": "merging"})
  monkeypatch.setattr(domain, "current_pull", lambda *args: (REPO, {**PULL, "merged": True, "merge_commit_sha": "landed"}))
  monkeypatch.setattr(domain, "perform_merge", lambda *args: pytest.fail("repeat"))
  assert report(setup)["run"]["items"][0]["merge_sha"] == "landed"


def test_temporarily_changed_head_cannot_erase_an_ambiguous_attempt(setup, monkeypatch):
  db, row, principal = setup
  calls = []
  def lose(*args):
    calls.append(1)
    raise TimeoutError()
  monkeypatch.setattr(domain, "perform_merge", lose)
  assert report(setup)["run"]["items"][0]["state"] == "merge_unknown"
  def unavailable(*args):
    raise HTTPException(409, "This head changed")
  monkeypatch.setattr(domain, "current_pull", unavailable)
  item = report(setup)["run"]["items"][0]
  assert item["state"] == "merge_unknown"
  assert item["merge_attempted"] is True
  monkeypatch.setattr(domain, "current_pull", lambda *args: (REPO, PULL))
  assert report(setup)["run"]["items"][0]["state"] == "merge_unknown"
  # A second grant cannot resurrect the same attempt either, even if the
  # visible first-row state was changed by temporary remote unavailability.
  # Raw legacy state: save_outcome itself refuses to rewrite a live merge.
  assert domain._cas_outcome(db, row, domain.key(TARGET), {**item, "state": "needs_you"})
  second = models.ContributionReviewRun(id="retry-grant", app_id=1, owner_id=principal.owner.id,
    request_id="retry-request", mode="review_merge", targets_json=[TARGET],
    outcomes_json={}, chat_id=row.chat_id, github_actor_id="42", app_nonce="nonce")
  db.add(second)
  db.commit()
  result = report((db, second, principal))["run"]["items"][0]
  assert result["review_selection_id"] == row.id
  assert calls == [1]


def test_queue_is_used_instead_of_direct_merge(setup, monkeypatch):
  monkeypatch.setattr(domain, "pull_checks", lambda *args: {**CHECKS, "isMergeQueueEnabled": True})
  monkeypatch.setattr(domain, "enqueue", lambda *args: {"id": "queue-1"})
  monkeypatch.setattr(domain, "perform_merge", lambda *args: pytest.fail("queue bypass"))
  assert report(setup)["run"]["items"][0]["state"] == "queued"


@pytest.mark.parametrize("changes", [
  {"reviewDecision": "CHANGES_REQUESTED"}, {"reviewDecision": "REVIEW_REQUIRED"},
  {"mergeStateStatus": "UNKNOWN"}, {"mergeStateStatus": "BLOCKED"},
  {"headRefOid": "c" * 40}, {"mergeable": "CONFLICTING"},
  {"commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "PENDING"}}}]}},
])
def test_github_blockers_stop_before_merge(changes):
  assert domain.merge_blocker(TARGET, REPO, PULL, {**CHECKS, **changes})


def opinion(login, state, commit=SHA, kind="User"):
  return {"state": state, "author": {"login": login, "__typename": kind}, "commit": {"oid": commit}}


def with_reviews(nodes):
  """GitHub's check read carrying these standing opinions; None when it carried none."""
  checks = {key: value for key, value in CHECKS.items() if key != "latestOpinionatedReviews"}
  return checks if nodes is None else {**checks, "latestOpinionatedReviews": {"nodes": nodes}}


@pytest.mark.parametrize("reviews, reason", [
  ([], "Nobody but the author has approved it yet."),
  ([opinion("qa-bot", "APPROVED", kind="Bot")], "Nobody but the author has approved it yet."),
  ([APPROVAL, opinion("bob", "CHANGES_REQUESTED", "c" * 40)], "bob asked for changes and hasn’t approved since."),
  (None, "This PR could not be read. Try again."),
], ids=["nobody", "only_a_bot", "older_change_request_stands", "reviews_unreadable"])
def test_merge_refused_unless_someone_else_approved_this_exact_head(setup, monkeypatch, reviews, reason):
  """The PR machine's merge guard replaces GitHub's reviewDecision, which is empty when no review is required."""
  monkeypatch.setattr(domain, "pull_checks", lambda *args: with_reviews(reviews))
  monkeypatch.setattr(domain, "perform_merge", lambda *a: pytest.fail("merged without an approval of this head"))
  item = report(setup)["run"]["items"][0]
  assert (item["state"], item["summary"]) == ("needs_you", reason)


def test_an_approval_withdrawn_while_the_merge_waited_for_its_locks_is_never_merged_on(setup, monkeypatch):
  """The merge guard was answered before the waits; it is asked again on GitHub's answer right before dispatch."""
  db, row, _ = setup
  real_transaction = merge_actions._github_connection_transaction

  @asynccontextmanager
  async def approval_dismissed_meanwhile():
    async with real_transaction():
      monkeypatch.setattr(domain, "pull_checks", lambda *args: with_reviews([]))
      yield

  monkeypatch.setattr(merge_actions, "_github_connection_transaction", approval_dismissed_meanwhile)
  monkeypatch.setattr(domain, "perform_merge", lambda *a: pytest.fail("merged after the approval was dismissed"))
  item = report(setup)["run"]["items"][0]
  assert (item["state"], item["summary"]) == ("needs_you", "Nobody but the author has approved it yet.")
  assert db.get(models.ContributionReviewRun, row.id).outcomes_json[domain.key(ITEM)]["merge_attempted"] is False


def test_merge_refused_when_only_approval_is_on_an_older_commit(setup, monkeypatch):
  monkeypatch.setattr(domain, "pull_checks", lambda *args: with_reviews([opinion("sam", "APPROVED", "c" * 40)]))
  monkeypatch.setattr(domain, "perform_merge", lambda *a: pytest.fail("merged on a stale approval"))
  assert report(setup)["run"]["items"][0]["summary"] == "The approval is for an older version."


def test_merge_refused_while_another_agent_works_on_the_same_pr(setup, monkeypatch):
  db, row, principal = setup
  chat = create_chat(id="other-review-chat", title="Other review")
  db.add(chat)
  db.add(models.ChatRun(id="other-run", chat_id=chat.id, status="running"))
  db.add(models.ContributionReviewRun(id="other", app_id=1, owner_id=row.owner_id,
    request_id="request-2", mode="review", targets_json=[TARGET], outcomes_json={},
    chat_id=chat.id, github_actor_id="42", app_nonce="nonce"))
  db.commit()
  monkeypatch.setattr(domain, "perform_merge", lambda *a: pytest.fail("merged under another agent"))
  item = report(setup)["run"]["items"][0]
  assert (item["state"], item["summary"]) == ("needs_you", "An agent is already working on this PR.")


@pytest.mark.parametrize("rollup", [None, {"state": "SUCCESS"}])
def test_merge_accepts_passing_or_absent_checks(rollup):
  checks = {**CHECKS, "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}}
  assert domain.merge_blocker(TARGET, REPO, PULL, checks) is None


@pytest.mark.parametrize("rollup", [{"state": "PENDING"}, {"state": "FAILURE"}, {}])
def test_merge_refuses_any_unsuccessful_rollup(rollup):
  checks = {**CHECKS, "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}}
  assert domain.merge_blocker(TARGET, REPO, PULL, checks)


def test_removed_permission_stops_merge():
  assert domain.merge_blocker(TARGET, {**REPO, "permissions": {}}, PULL, CHECKS)


def test_live_target_branch_not_pull_comparison_base_binds_selection():
  pull = {**PULL, "base": {"ref": "main", "sha": "c" * 40},
    "head": {"sha": SHA, "repo": {"id": 1, "full_name": "example/project"}, "ref": "topic"}}
  def gh(cwd, command, endpoint):
    value = REPO if endpoint == "repos/example/project" else REF if "/git/ref/" in endpoint else pull
    return SimpleNamespace(stdout=json.dumps(value))
  target = domain.inspect_target(gh, "/tmp", ITEM, "review_merge")
  assert target["base_sha"] == BASE


@pytest.mark.parametrize("queued", [False, True])
def test_target_branch_advance_after_preflight_stops_before_public_action(setup, monkeypatch, queued):
  monkeypatch.setattr(domain, "pull_checks", lambda *args: {**CHECKS, "isMergeQueueEnabled": queued})
  monkeypatch.setattr(domain, "assert_current_base", lambda *args: (_ for _ in ()).throw(
    HTTPException(409, "The target branch changed.")))
  monkeypatch.setattr(domain, "perform_merge", lambda *args: pytest.fail("stale-base merge"))
  monkeypatch.setattr(domain, "enqueue", lambda *args: pytest.fail("stale-base enqueue"))
  with pytest.raises(HTTPException) as error:
    report(setup)
  assert error.value.status_code == 409
  assert setup[1].outcomes_json == {}


def test_merge_call_binds_sha_without_admin_bypass():
  calls = []
  def gh(*args):
    calls.append(args)
    return SimpleNamespace(stdout=json.dumps({"merged": True}))
  domain.perform_merge(gh, "/tmp", TARGET, REPO)
  assert f"sha={SHA}" in calls[0]
  assert not any("admin" in str(a) for a in calls[0])


@pytest.mark.parametrize("payload", ["null", "[]", '"merged"'])
def test_merge_call_rejects_non_object_confirmation(payload):
  def gh(*args):
    return SimpleNamespace(stdout=payload)
  with pytest.raises(ContributionSubmitError) as error:
    domain.perform_merge(gh, "/tmp", TARGET, REPO)
  assert error.value.code == "merge_response_invalid_shape"
  assert error.value.message == "GitHub returned an unexpected merge confirmation shape."


def test_merge_call_rejects_unreadable_confirmation():
  def gh(*args):
    return SimpleNamespace(stdout="not json")
  with pytest.raises(ContributionSubmitError) as error:
    domain.perform_merge(gh, "/tmp", TARGET, REPO)
  assert error.value.code == "merge_response_unreadable"
  assert error.value.message == "GitHub returned an unreadable merge confirmation."


def test_queue_call_binds_sha_and_never_jumps():
  calls = []
  def gh(*args, **kwargs):
    calls.append(args)
    assert kwargs == {"check": False}
    return SimpleNamespace(stdout=json.dumps({"data": {"enqueuePullRequest": {
      "mergeQueueEntry": {"id": "queue-1"}
    }}}))
  domain.enqueue(gh, "/tmp", TARGET)
  assert f"head={SHA}" in calls[0]
  assert "jump:false" in " ".join(str(a) for a in calls[0])
  assert "expectedHeadOid:$head" in " ".join(str(a) for a in calls[0])


def test_selection_rejects_changed_head_before_grant():
  def gh(cwd, command, endpoint):
    return SimpleNamespace(stdout=json.dumps(REPO if endpoint.endswith("project") else PULL))
  with pytest.raises(HTTPException):
    domain.inspect_target(gh, "/tmp", {**ITEM, "head_sha": "c" * 40}, "review")


def test_changed_remote_head_becomes_visible_needs_you(setup, monkeypatch):
  def changed(*args):
    raise HTTPException(409, "The remote head changed.")
  monkeypatch.setattr(domain, "current_pull", changed)
  assert report(setup)["run"]["state"] == "needs_you"


def test_unknown_queue_policy_never_uses_direct_merge():
  assert domain.merge_blocker(TARGET, REPO, PULL, {**CHECKS, "isMergeQueueEnabled": None})


def test_start_idempotency_reuses_exact_chat_and_does_not_regrant_mode(setup, monkeypatch):
  db, row, principal = setup
  db.add(models.ChatRun(id="existing-run", chat_id=row.chat_id, status="completed"))
  db.commit()
  async def forbidden(**kwargs):
    pytest.fail("Duplicate review start")
  monkeypatch.setattr(routes, "start_programmatic_chat_turn", forbidden)
  principal = Principal(owner=principal.owner, app_id=None)
  body = routes.StartReviews(request_id=row.request_id, mode="review_merge", items=[ITEM])
  result = asyncio.run(routes.start_reviews(1, body, db, principal))
  assert result["run"]["chat_id"] == row.chat_id
  with pytest.raises(HTTPException) as error:
    asyncio.run(routes.start_reviews(1, body.model_copy(update={"mode": "review"}), db, principal))
  assert error.value.status_code == 409


def test_start_persists_selection_before_task_admission(setup, monkeypatch):
  db, row, principal = setup
  settle_fixture_review(db, row)
  monkeypatch.setattr(domain, "inspect_target", lambda *args: TARGET)
  monkeypatch.setattr(routes, "resolve_round_choice", lambda db: {
    "provider": "codex", "model": "gpt-5", "effort": "xhigh",
  })
  called = []
  async def start(**kwargs):
    created = db.query(models.ContributionReviewRun).filter_by(request_id="brand-new").one()
    assert created.chat_id == kwargs["chat_id"]
    assert created.targets_json == [TARGET]
    called.append(kwargs)
    return True
  monkeypatch.setattr(routes, "start_programmatic_chat_turn", start)
  principal = Principal(owner=principal.owner, app_id=None)
  body = routes.StartReviews(request_id="brand-new", mode="review", items=[ITEM])
  result = asyncio.run(routes.start_reviews(1, body, db, principal))
  assert result["run"]["mode"] == "review"
  assert len(called) == 1
  created = db.get(models.Chat, result["run"]["chat_id"])
  assert created.provider == "codex"
  assert created.agent_settings_json == {
    "model": "gpt-5", "effort": "xhigh",
  }


def test_concurrent_outcome_cas_cannot_claim_second_public_action(setup):
  db, row, _ = setup
  other = SessionLocal()
  stale = other.get(models.ContributionReviewRun, row.id)
  domain.save_outcome(db, row, domain.key(ITEM), {"state": "merging"})
  with pytest.raises(HTTPException) as error:
    domain.save_outcome(other, stale, domain.key(ITEM), {"state": "merging"})
  assert error.value.status_code == 409
  other.close()


def test_agent_without_explicit_chat_consent_cannot_mint_merge_grant(setup):
  db, row, principal = setup
  body = routes.StartReviews(request_id="not-approved", mode="review_merge", items=[ITEM])
  with pytest.raises(HTTPException) as error:
    asyncio.run(routes.start_reviews(1, body, db, principal))
  assert error.value.status_code == 403


def approved_body(request_id="chat-approved"):
  return routes.StartReviews(request_id=request_id, mode="review_merge", items=[ITEM], options=VERDICTS,
    chat_approval={"context": "The owner said: review this exact PR and merge it if safe."})


def snapshot_owning_chat(db, principal):
  choice = routes.resolve_round_choice(db)
  chat = db.get(models.Chat, principal.chat_id)
  chat.provider = choice["provider"]
  chat.agent_settings_json = {"model": choice["model"], "effort": choice.get("effort")}
  db.commit()


def test_explicit_chat_consent_stays_in_owning_chat_with_durable_provenance(setup, monkeypatch):
  db, fixture_run, principal = setup
  settle_fixture_review(db, fixture_run)
  snapshot_owning_chat(db, principal)
  monkeypatch.setattr(domain, "inspect_target", lambda *args: TARGET)
  async def forbidden(**kwargs):
    pytest.fail("Approval must not create a second review conversation")
  monkeypatch.setattr(routes, "start_programmatic_chat_turn", forbidden)
  body = approved_body()
  result = asyncio.run(routes.start_reviews(1, body, db, principal))
  row = db.get(models.ContributionReviewRun, result["run"]["id"])
  assert row.chat_id == principal.chat_id
  assert row.targets_json[0]["approval"] == {
    "source": "chat", "chat_id": principal.chat_id, "run_id": principal.run_id,
    "context": body.chat_approval.context,
  }
  assert row.outcomes_json == {}
  assert f"/{row.id}/outcomes" in result["brief"]
  again = asyncio.run(routes.start_reviews(1, body, db, principal))
  assert again["run"]["id"] == row.id
  # An app confirmation of the very same request observes the existing owner;
  # it neither requires chat provenance nor launches another review.
  owner = Principal(owner=principal.owner, app_id=None)
  app_body = body.model_copy(update={"chat_approval": None})
  assert asyncio.run(routes.start_reviews(1, app_body, db, owner))["run"]["id"] == row.id


@pytest.mark.parametrize("change", ["child", "wrong_app", "missing_chat", "missing_run", "stopped"])
def test_chat_consent_requires_live_top_level_owner_run(setup, change):
  db, _, principal = setup
  if change == "child":
    principal.delegation_id = "delegated-child"
  elif change == "wrong_app":
    principal.app_id = 2
    principal.scope = "app"
  elif change == "missing_chat":
    principal.chat_id = None
  elif change == "missing_run":
    principal.run_id = None
  else:
    db.get(models.ChatRun, principal.run_id).status = "stopped"
    db.commit()
  with pytest.raises(HTTPException) as error:
    asyncio.run(routes.start_reviews(1, approved_body(), db, principal))
  assert error.value.status_code in {403, 409}
  assert db.query(models.ContributionReviewRun).count() == 1


@pytest.mark.parametrize("app_id", [None, 1])
def test_owner_and_app_controls_cannot_forge_chat_provenance(setup, app_id):
  db, _, principal = setup
  principal = Principal(owner=principal.owner, app_id=app_id)
  with pytest.raises(HTTPException) as error:
    asyncio.run(routes.start_reviews(1, approved_body(), db, principal))
  assert error.value.status_code == 403


def test_blank_consent_attestation_is_not_approval():
  from pydantic import ValidationError
  with pytest.raises(ValidationError):
    routes.ChatApproval(context="  ")


def test_real_app_scope_guard_still_rejects_other_apps(setup, monkeypatch):
  from app.github_contributions import _validate_submit_app
  db, _, principal = setup
  db.add(models.App(id=2, name="Other", slug="other", source_dir="test-other",
                    github_access=True, token_nonce="other-nonce"))
  db.commit()
  monkeypatch.setattr(routes, "_validate_submit_app", _validate_submit_app)
  principal = Principal(owner=principal.owner, app_id=2, scope="app", app_instance_id="other-nonce")
  body = approved_body().model_copy(update={"chat_approval": None})
  with pytest.raises(HTTPException) as error:
    asyncio.run(routes.start_reviews(1, body, db, principal))
  assert error.value.status_code == 403


def test_http_admission_accepts_explicit_chat_consent_but_not_an_unapproved_agent(setup, monkeypatch):
  from fastapi import FastAPI
  from fastapi.testclient import TestClient
  db, fixture_run, principal = setup
  settle_fixture_review(db, fixture_run)
  snapshot_owning_chat(db, principal)
  application = FastAPI()
  application.include_router(routes.router)
  application.dependency_overrides[routes.get_db] = lambda: db
  application.dependency_overrides[routes.get_principal] = lambda: principal
  monkeypatch.setattr(domain, "inspect_target", lambda *args: TARGET)
  with TestClient(application) as client:
    body = approved_body().model_dump()
    response = client.post("/api/github/contributions/1/review-runs", json={**body, "chat_approval": None})
    assert response.status_code == 403
    response = client.post("/api/github/contributions/1/review-runs", json=body)
    assert response.status_code == 200
    assert response.json()["run"]["chat_id"] == principal.chat_id
    principal.delegation_id = "child"
    response = client.post("/api/github/contributions/1/review-runs", json=body)
    assert response.status_code == 403


def test_chat_cannot_rebind_an_existing_other_conversations_selection(setup):
  db, row, principal = setup
  db.add(create_chat(id="other-chat", title="Other"))
  db.add(models.ChatRun(id="other-run", chat_id="other-chat", status="running"))
  db.commit()
  principal.chat_id, principal.run_id = "other-chat", "other-run"
  with pytest.raises(HTTPException) as error:
    asyncio.run(routes.start_reviews(1, approved_body(row.request_id), db, principal))
  assert error.value.status_code == 409
  assert error.value.detail["chat_id"] == row.chat_id


@pytest.mark.parametrize("revoke", ["stop", "capability", "nonce", "uninstall"])
def test_chat_admission_rechecks_revocation_after_remote_inspection(setup, monkeypatch, revoke):
  db, fixture_run, principal = setup
  settle_fixture_review(db, fixture_run)
  def inspect(*args):
    if revoke == "stop":
      db.get(models.ChatRun, principal.run_id).status = "stopped"
    else:
      app = db.get(models.App, 1)
      if revoke == "capability":
        app.github_access = False
      elif revoke == "nonce":
        app.token_nonce = "changed"
      else:
        from app.timeutil import now_naive_utc
        app.deleted_at = now_naive_utc()
    db.commit()
    return TARGET
  monkeypatch.setattr(domain, "inspect_target", inspect)
  with pytest.raises(HTTPException) as error:
    asyncio.run(routes.start_reviews(1, approved_body(), db, principal))
  assert error.value.status_code == 409
  assert error.value.detail != "An agent is already working on this PR."
  assert db.query(models.ContributionReviewRun).count() == 1


def test_peer_owns_exact_merge_so_review_links_to_it_without_public_action(setup, monkeypatch):
  from app import agent_work_claims
  db, _, principal = setup
  db.add(create_chat(id="peer-chat", title="Existing owner"))
  db.add(models.ChatRun(id="peer-run", chat_id="peer-chat", status="running"))
  db.commit()
  agent_work_claims.claim_work(db, owner_id=principal.owner.id,
    chat_id="peer-chat", run_id="peer-run", work_key=domain.merge_work_key(TARGET),
    summary="Own this exact merge")
  monkeypatch.setattr(domain, "perform_merge", lambda *args: pytest.fail("Another chat owns it"))
  item = report(setup)["run"]["items"][0]
  assert item["state"] == "needs_you"
  assert item["review_chat_id"] == "peer-chat"
  assert item["goal_follow_status"] == "no_open_top_level_goal"
  assert "No new Goal follow was created" in item["summary"]


@pytest.mark.parametrize("follow_status", ["followed", "result_owed"])
def test_peer_claim_result_only_promises_goal_follow_when_registered(setup, monkeypatch, follow_status):
  from app import agent_work_claims
  db, row, principal = setup
  monkeypatch.setattr(agent_work_claims, "claim_work", lambda *args, **kwargs: {
    "state": "held_by_peer", "owner_chat_id": "peer-chat", "follow_status": follow_status,
  })
  result = domain.arm_merge(db, row, TARGET, {"head_sha": SHA}, principal)
  assert result["goal_follow_status"] == follow_status
  assert "Your Goal follows this claim" in result["summary"]


def test_an_unconfirmed_one_tap_merge_of_this_head_stops_a_review_merge_from_arming(setup):
  db, row, principal = setup
  db.add(models.DirectMergeAttempt(owner_id=row.owner_id, work_key=domain.merge_work_key(TARGET),
                                   state="unknown", armed_at=domain.utc_now_iso()))
  db.commit()
  result = domain.arm_merge(db, row, TARGET, {"head_sha": SHA}, principal)
  assert result["state"] == "needs_you" and "one-tap Merge" in result["summary"]
  assert not domain.merge_attempted(row.outcomes_json.get(domain.key(TARGET), {}))


@pytest.mark.parametrize("conflict", [
  "The claim changed while following; inspect it before retrying.",
  "Transfer would create a direct Goal dependency cycle.",
])
def test_claim_conflict_returns_409_without_merge_or_false_goal_follow(setup, monkeypatch, conflict):
  from app import agent_work_claims
  db, row, _ = setup
  monkeypatch.setattr(agent_work_claims, "claim_work", lambda *args, **kwargs:
    (_ for _ in ()).throw(ValueError(conflict)))
  monkeypatch.setattr(domain, "perform_merge", lambda *args: pytest.fail("Claim conflict must not merge"))
  with pytest.raises(HTTPException) as error:
    report(setup)
  assert error.value.status_code == 409
  assert "No merge attempt was started" in error.value.detail
  assert "no new Goal follow was created" in error.value.detail
  db.refresh(row)
  assert row.outcomes_json == {}


@pytest.mark.parametrize("state", ["merging", "merge_unknown", "queued", "merged"])
def test_overlapping_batches_in_same_chat_cannot_repeat_exact_public_attempt(setup, monkeypatch, state):
  db, row, principal = setup
  earlier = models.ContributionReviewRun(id="earlier-batch", app_id=1, owner_id=principal.owner.id,
    request_id="earlier-request", mode="review_merge", targets_json=[TARGET],
    outcomes_json={domain.key(TARGET): {"state": state, "head_sha": SHA}},
    chat_id=row.chat_id, github_actor_id="42", app_nonce="nonce")
  db.add(earlier)
  db.commit()
  monkeypatch.setattr(domain, "perform_merge", lambda *args: pytest.fail("Repeated exact public action"))
  item = report(setup)["run"]["items"][0]
  assert item["state"] == "needs_you"
  assert item["review_selection_id"] == earlier.id
  assert item["review_chat_id"] == earlier.chat_id


def test_prior_attempt_of_different_head_does_not_consume_current_approval(setup, monkeypatch):
  db, row, principal = setup
  earlier = models.ContributionReviewRun(id="older-head", app_id=1, owner_id=principal.owner.id,
    request_id="older-request", mode="review_merge", targets_json=[{**TARGET, "head_sha": "c" * 40}],
    outcomes_json={domain.key(TARGET): {"state": "merged", "head_sha": "c" * 40}},
    chat_id=row.chat_id, github_actor_id="42", app_nonce="nonce")
  db.add(earlier)
  db.commit()
  monkeypatch.setattr(domain, "perform_merge", lambda *args: {"merged": True, "sha": "landed"})
  assert report(setup)["run"]["items"][0]["state"] == "merged"


@pytest.mark.parametrize("same_grant", [False, True])
def test_concurrent_overlapping_grants_share_one_database_attempt_fence(setup, monkeypatch, same_grant):
  from concurrent.futures import ThreadPoolExecutor
  from threading import Barrier
  from app import agent_work_claims
  db, row, principal = setup
  second = models.ContributionReviewRun(id="concurrent-batch", app_id=1, owner_id=principal.owner.id,
    request_id="concurrent-request", mode="review_merge", targets_json=[TARGET],
    outcomes_json={}, chat_id=row.chat_id, github_actor_id="42", app_nonce="nonce")
  db.add(second)
  db.commit()
  real_claim = agent_work_claims.claim_work
  ready = Barrier(2)
  def claim(*args, **kwargs):
    result = real_claim(*args, **kwargs)
    ready.wait(timeout=10)
    return result
  monkeypatch.setattr(agent_work_claims, "claim_work", claim)
  def arm(row_id):
    with SessionLocal() as session:
      current = session.get(models.ContributionReviewRun, row_id)
      return domain.arm_merge(session, current, TARGET,
        {"state": "all_clear", "head_sha": SHA}, principal)
  with ThreadPoolExecutor(max_workers=2) as pool:
    results = list(pool.map(arm, [row.id, row.id if same_grant else second.id]))
  assert sum(result is None for result in results) == 1
  assert sum(result is not None and result["state"] == ("merging" if same_grant else "needs_you") for result in results) == 1


def test_reconnected_github_identity_cannot_spend_grant(setup, monkeypatch):
  monkeypatch.setattr(domain, "read", lambda *args: {"id": 99})
  monkeypatch.setattr(domain, "perform_merge", lambda *args: pytest.fail("wrong actor"))
  assert report(setup)["run"]["items"][0]["state"] == "needs_you"


@pytest.mark.parametrize("revoke", ["stop", "capability", "nonce", "uninstall"])
def test_stop_or_permission_revocation_during_preflight_prevents_merge(setup, monkeypatch, revoke):
  db, row, _ = setup
  def checks(*args):
    if revoke == "stop":
      db.get(models.ChatRun, "physical-run").status = "stopped"
    else:
      app = db.get(models.App, 1)
      if revoke == "capability":
        app.github_access = False
      elif revoke == "nonce":
        app.token_nonce = "replacement"
      else:
        from app.timeutil import now_naive_utc
        app.deleted_at = now_naive_utc()
    db.commit()
    return CHECKS
  monkeypatch.setattr(domain, "pull_checks", checks)
  monkeypatch.setattr(domain, "perform_merge", lambda *args: pytest.fail("revoked grant"))
  with pytest.raises(HTTPException) as error:
    report(setup)
  assert error.value.status_code == 409


def test_view_reads_an_item_saved_without_state_as_reviewing(setup):
  """Partial items (e.g. only reviewer steps) must not break the run view."""
  db, row, _ = setup
  domain.save_outcome(db, row, domain.key(ITEM), {"reviewer_steps": []})
  assert domain.view(row)["state"] == "reviewing"

def test_stopped_review_is_visible_not_forever_reviewing(setup):
  db, row, principal = setup
  db.get(models.ChatRun, "physical-run").status = "stopped"
  db.commit()
  result = routes.list_reviews(1, db, principal)
  assert result["runs"][0]["state"] == "needs_you"
  assert "stopped" in result["runs"][0]["summary"]


def test_failed_review_says_why_the_conversation_stopped(setup):
  """Out of credits or a provider block is shown, not only 'stopped'."""
  db, row, principal = setup
  db.get(models.ChatRun, "physical-run").status = "failed"
  db.commit()
  chat = db.get(models.Chat, row.chat_id)
  chat_writer.get_writer().submit(chat_writer.ReplaceTranscript(chat_id=chat.id, messages=[
    {"role": "assistant", "id": "a1", "content": "",
     "blocks": [{"type": "error", "message": "Your workspace is out of credits. Add credits to continue."}]}
  ])).result(30)
  db.expire_all()
  summary = routes.list_reviews(1, db, principal)["runs"][0]["summary"]
  assert summary == "The review conversation stopped: Your workspace is out of credits. Add credits to continue."


def test_open_owner_card_is_waiting_not_stopped(setup):
  """A turn that ended on a question card reads as waiting, whatever its run status."""
  db, row, principal = setup
  db.get(models.ChatRun, "physical-run").status = "interrupted"
  db.get(models.Chat, row.chat_id).pending_question_id = "question-1"
  db.commit()
  for view in (routes.list_reviews(1, db, principal)["runs"][0],
               routes.get_review(1, row.id, db, principal)["run"]):
    assert view["state"] == "needs_you"
    assert view["execution_state"] == "awaiting_owner"
    assert view["summary"] == "The review conversation asked you a question. It continues when you answer."


def test_bound_run_permission_is_checked_after_remote_preflight(setup, monkeypatch):
  # Check order explicitly: no public attempt can be durably armed first.
  db, row, _ = setup
  def forbid(*args):
    assert row.outcomes_json == {}
    raise HTTPException(409, "Stopped")
  monkeypatch.setattr(routes, "_assert_execution_live", forbid)
  with pytest.raises(HTTPException):
    report(setup)
  assert row.outcomes_json == {}


def test_already_queued_exact_head_is_observed_not_enqueued_again(setup, monkeypatch):
  monkeypatch.setattr(domain, "pull_checks", lambda *args: {
    **CHECKS, "isMergeQueueEnabled": True,
    # GitHub's headCommit is the synthetic merge-group commit, not the PR head.
    "mergeQueueEntry": {"id": "existing", "headCommit": {"oid": "c" * 40}},
  })
  monkeypatch.setattr(domain, "enqueue", lambda *args: pytest.fail("already queued"))
  assert report(setup)["run"]["items"][0]["queue_entry_id"] == "existing"


def test_ambiguous_queue_attempt_reconciles_attached_entry(setup, monkeypatch):
  db, row, _ = setup
  domain.save_outcome(db, row, domain.key(ITEM), {
    "state": "merge_unknown", "head_sha": SHA, "merge_attempted": True,
  })
  monkeypatch.setattr(domain, "pull_checks", lambda *args: {
    **CHECKS, "isMergeQueueEnabled": True,
    "mergeQueueEntry": {"id": "existing", "headCommit": {"oid": "c" * 40}},
  })
  monkeypatch.setattr(domain, "enqueue", lambda *args: pytest.fail("must not retry"))
  item = report(setup)["run"]["items"][0]
  assert item["state"] == "queued"
  assert item["queue_entry_id"] == "existing"


@pytest.mark.parametrize("field,value", [("base_ref", "release"), ("base_sha", "c" * 40)])
def test_same_head_retarget_before_approval_cannot_mint_grant(field, value):
  def gh(cwd, command, endpoint):
    result = REPO if endpoint == "repos/example/project" else REF if "/git/ref/" in endpoint else PULL
    return SimpleNamespace(stdout=json.dumps(result))
  with pytest.raises(HTTPException) as error:
    domain.inspect_target(gh, "/tmp", {**ITEM, field: value}, "review_merge")
  assert error.value.status_code == 409


@pytest.mark.parametrize("attempted", [False, True])
@pytest.mark.parametrize("head", [None, "d" * 40])
def test_queue_observation_cannot_reconcile_an_unconfirmed_or_new_head(setup, monkeypatch, attempted, head):
  db, row, _ = setup
  if attempted:
    domain.save_outcome(db, row, domain.key(ITEM), {
      "state": "merge_unknown", "head_sha": SHA, "merge_attempted": True,
    })
  monkeypatch.setattr(domain, "pull_checks", lambda *args: {
    **CHECKS, "headRefOid": head, "isMergeQueueEnabled": True,
    "mergeQueueEntry": {"id": "new-head-entry"},
  })
  monkeypatch.setattr(domain, "enqueue", lambda *args: pytest.fail("must not enqueue"))
  monkeypatch.setattr(domain, "perform_merge", lambda *args: pytest.fail("must not merge"))
  item = report(setup)["run"]["items"][0]
  assert item["state"] == ("merge_unknown" if attempted else "needs_you")
  assert "queue_entry_id" not in item
  if attempted:
    assert item["merge_attempted"] is True


def test_live_target_lookup_preserves_slash_containing_branch():
  endpoints = []
  def gh(cwd, command, endpoint):
    endpoints.append(endpoint)
    return SimpleNamespace(stdout=json.dumps(REF))
  assert domain.base_head(gh, "/tmp", ITEM["repo"], "release/stable") == BASE
  assert endpoints == ["repos/example/project/git/ref/heads/release%2Fstable"]


@pytest.mark.parametrize("sha", [None, "", "short", 123])
def test_missing_live_target_head_cannot_confirm_selection(sha):
  def gh(*args):
    return SimpleNamespace(stdout=json.dumps({"object": {"sha": sha}}))
  with pytest.raises(HTTPException) as error:
    domain.base_head(gh, "/tmp", ITEM["repo"], "main")
  assert error.value.status_code == 409


def test_base_advance_rejects_real_ref_lookup():
  def gh(*args):
    return SimpleNamespace(stdout=json.dumps({"object": {"sha": "c" * 40}}))
  with pytest.raises(HTTPException) as error:
    domain.assert_current_base(gh, "/tmp", TARGET)
  assert error.value.status_code == 409


@pytest.mark.parametrize("state", ["queued", "merge_unknown"])
def test_attempted_queue_reconciliation_does_not_require_unchanged_base(setup, monkeypatch, state):
  db, row, _ = setup
  domain.save_outcome(db, row, domain.key(ITEM), {
    "state": state, "head_sha": SHA, "merge_attempted": True,
  })
  monkeypatch.setattr(domain, "assert_current_base", lambda *args: pytest.fail("read-only reconciliation"))
  monkeypatch.setattr(domain, "pull_checks", lambda *args: {
    **CHECKS, "isMergeQueueEnabled": True, "mergeQueueEntry": {"id": "existing"},
  })
  monkeypatch.setattr(domain, "enqueue", lambda *args: pytest.fail("must not retry"))
  assert report(setup)["run"]["items"][0]["state"] == "queued"


def _public_review_run(setup):
  db, row, _ = setup
  row.mode = "review"
  row.options_json = {"post_review": True}
  db.commit()
  return db, row


def test_owner_requested_review_is_posted_once_as_a_comment_on_the_exact_head(setup, monkeypatch):
  db, row = _public_review_run(setup)
  posts = []
  def post(_gh, _cwd, target, body):
    db.refresh(row)
    assert row.outcomes_json[domain.key(ITEM)]["public_review"]["state"] == "posting", "receipt before I/O"
    posts.append((target["head_sha"], body))
    return DispatchResult.confirmed({"id": 9, "url": "https://github.com/example/project/pull/7#pullrequestreview-9"})
  monkeypatch.setattr(public, "post_review", post)
  monkeypatch.setattr(domain, "perform_merge", lambda *a: pytest.fail("review only merged"))
  item = report(setup, publish=True)["run"]["items"][0]
  assert item["state"] == "all_clear"
  assert item["public_review"]["state"] == "posted" and item["public_review"]["id"] == 9
  assert "evidence" not in item["public_review"]
  assert item["summary"] == "Full diff reviewed"
  assert posts[0][0] == SHA and "All clear" in posts[0][1] and "Full diff reviewed" in posts[0][1]
  with pytest.raises(HTTPException):
    report(setup, publish=True, state="needs_you", summary="A later continuation")
  assert len(posts) == 1, "an item's review is posted at most once"


def test_lost_review_post_is_unknown_and_never_replayed(setup, monkeypatch):
  _public_review_run(setup)
  calls = []
  def lost(*args):
    calls.append(1)
    return DispatchResult.unknown("lost response")
  monkeypatch.setattr(public, "post_review", lost)
  assert report(setup, publish=True)["run"]["items"][0]["public_review"]["state"] == "unknown"
  report(setup, publish=True)
  assert calls == [1]


def test_reviews_are_private_without_the_opt_in_or_outside_review_only(setup, monkeypatch):
  db, row, _ = setup
  monkeypatch.setattr(public, "post_review", lambda *a: pytest.fail("posted without consent"))
  row.mode = "review"
  db.commit()
  assert "public_review" not in report(setup)["run"]["items"][0]
  row.mode = "review_merge"
  row.options_json = {"post_review": True}
  row.outcomes_json = {}
  db.commit()
  monkeypatch.setattr(domain, "perform_merge", lambda *a: pytest.fail("merged without the requested post"))
  # A merge grant that also posts cannot merge an unpublished all clear.
  with pytest.raises(HTTPException) as refused:
    report(setup)
  assert refused.value.status_code == 422
  db.refresh(row)
  assert row.outcomes_json == {}


def test_changed_github_account_skips_the_public_review(setup, monkeypatch):
  _public_review_run(setup)
  monkeypatch.setattr(domain, "read", lambda *args: {"id": 99})
  monkeypatch.setattr(public, "post_review", lambda *a: pytest.fail("posted as another account"))
  assert report(setup, publish=True)["run"]["items"][0]["public_review"]["state"] == "not_dispatched"


def test_post_review_writes_a_comment_review_bound_to_the_head():
  calls = []
  def gh(_cwd, *args, **kwargs):
    calls.append((args, kwargs))
    return SimpleNamespace(stdout='{"id": 5, "html_url": "https://github.com/x"}')
  result = public.post_review(gh, "/tmp", TARGET, "Body")
  assert result.state == "confirmed" and result.receipt["id"] == 5
  args, kwargs = calls[0]
  payload = json.loads(kwargs["input_text"])
  assert payload["event"] == "COMMENT" and payload["commit_id"] == SHA
  assert args[-2:] == ("--input", "-")


@pytest.mark.parametrize("mode", ["review", "review_merge"])
def test_contribute_no_op_takeover_options_still_start_plain_reviews(setup, monkeypatch, mode):
  """The installed Contribute app always sends max_rounds: null; main accepted it."""
  from app import contribution_review_presets as presets
  db, fixture_run, principal = setup
  settle_fixture_review(db, fixture_run)
  snapshot_owning_chat(db, principal)
  monkeypatch.setattr(domain, "inspect_target", lambda *args: TARGET)
  verdicts = VERDICTS if mode == "review_merge" else {}
  sent = {"max_rounds": None, "fix_prompt": presets.FIX_PROMPT, "autopilot": False, **verdicts}
  preview = routes.review_preview(1, routes.ReviewPreview(mode=mode, options=sent), db, principal)
  assert preview == routes.review_preview(1, routes.ReviewPreview(mode=mode, options=verdicts), db, principal)
  assert not {"max_rounds", "fix_prompt"} & preview["options"].keys()
  body = approved_body().model_copy(update={"mode": mode, "options": routes.ReviewOptions(**sent)})
  row = db.get(models.ContributionReviewRun,
                asyncio.run(routes.start_reviews(1, body, db, principal))["run"]["id"])
  assert not {"max_rounds", "fix_prompt"} & row.options_json.keys()
  assert row.options_json["input_options"] == verdicts
  with pytest.raises(HTTPException) as refused:
    routes.review_preview(1, routes.ReviewPreview(mode=mode, options={"max_rounds": 2}), db, principal)
  assert refused.value.status_code == 422
