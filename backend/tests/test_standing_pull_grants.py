"""The owner's standing approval for their own reviewed pull requests.

With no grant every merge, opening for review and repair push needs the card.
With one, an independent all-clear of the exact head and base (and passing
checks, for a merge) of the owner's own PR in the granted organization stands
in for the card; anything short of that still needs it. Only the owner's own
session creates a grant.
"""
import asyncio
from dataclasses import replace

import pytest
from fastapi import HTTPException

from app import contribution_review_runs as reviews, models
from app.deps import Principal
from app.routes import contribution_reviews as routes
from app.routes import standing_pull_grants as standing
from tests.test_contribution_review_runs import setup, ITEM, SHA, BASE, CHECKS, PULL, REPO  # noqa: F401
from tests.test_contribution_review_workflows import NEW, takeover
from tests.test_chat_approved_review_actions import proposed, core_run  # noqa: F401

OWN_PULL = {**PULL, "user": {"id": 42, "login": "owner-login"}}
ACCOUNT = {"id": 42, "login": "owner-login"}
RECEIPT = {"id": "receipt-1", "head_sha": SHA, "base_sha": BASE, "state": "all_clear",
           "tests_passed": True, "delegation_id": "reviewer-1"}


def refused(call, *args, **kwargs) -> HTTPException:
  with pytest.raises(HTTPException) as caught:
    call(*args, **kwargs)
  return caught.value


def owner_session(principal):
  return Principal(owner=principal.owner, app_id=None)


def grant(db, principal, repo_owner="example"):
  return asyncio.run(standing.create_grant(standing.GrantRequest(repo_owner=repo_owner), db, owner_session(principal)))


def own_takeover(db, row):
  row.targets_json = [{**row.targets_json[0], "role": "author"}]
  db.commit()
  return core_run(db, row)


def all_clear(db, row, receipt=RECEIPT, **item):
  reviews.save_outcome(db, row, reviews.key(ITEM), {"state": "all_clear", "head_sha": SHA,
    "independent_receipt_id": receipt["id"], "independent_reviews": [receipt], **item})


def act(db, principal, action, **payload):
  intent = standing.StandingIntent(action=action, payload={"run_id": "batch", "repo": ITEM["repo"],
    "number": ITEM["number"], "head_sha": SHA, **payload})
  return asyncio.run(standing.act_under_standing_grant(intent, db, principal))


@pytest.fixture
def landing(setup, monkeypatch):
  """An all-clear "Finish it for me" run on the owner's own PR, with the two GitHub effects recorded."""
  db, row, principal = takeover(setup, monkeypatch)
  own_takeover(db, row)
  all_clear(db, row)
  monkeypatch.setattr(reviews, "current_pull", lambda *args: (REPO, OWN_PULL))
  monkeypatch.setattr(reviews, "read", lambda *args: ACCOUNT)
  effects = []

  async def merge(gh, cwd, body, authorize, db_, owner_id, *, pr_job, expected_identity=None, expected_base_sha=None):
    authorize()
    effects.append(("merge", body.head_sha, expected_identity, expected_base_sha))
    return {"state": "queued", "repo": body.repo, "number": body.number, "head_sha": body.head_sha}

  async def status(gh, cwd, name, body, authorize, pr_job, *, expected_identity=None):
    authorize()
    effects.append((name, body.head_sha, expected_identity))
    return {"state": name, "repo": body.repo, "number": body.number, "head_sha": body.head_sha}

  monkeypatch.setattr(routes.direct_merge, "merge_exact_pull", merge)
  monkeypatch.setattr(routes.pull_status, "change_pull_status", status)
  return db, row, principal, effects


def uses(db):
  return db.query(models.StandingPullGrantUse).order_by(models.StandingPullGrantUse.created_at).all()


def test_without_a_grant_every_action_needs_the_card(landing):
  db, row, principal, effects = landing
  for action in ("merge", "ready"):
    error = refused(act, db, principal, action)
    assert error.status_code == 403 and "approval card" in error.detail
  assert effects == [] and uses(db) == []


def test_a_grant_and_an_independent_all_clear_with_green_checks_merge_without_a_card(landing):
  db, row, principal, effects = landing
  saved = grant(db, principal)
  assert saved["repo_owner"] == "example" and saved["account"]
  answer = act(db, principal, "merge")
  assert answer["state"] == "queued" and answer["standing_grant"]["grant_id"] == saved["id"]
  assert effects == [("merge", SHA, {"repo": ITEM["repo"], "pr_id": "PR_7", "actor_id": 42, "method": "squash"}, BASE)]
  [use] = uses(db)
  assert (use.action, use.state, use.head_sha, use.chat_id) == ("merge", "done", SHA, row.chat_id)
  assert use.evidence_json == {"independent_receipt_id": "receipt-1", "base_sha": BASE}
  assert db.query(models.OwnerInputRequest).count() == 0


def test_a_grant_opens_the_reviewed_draft_for_review(landing):
  db, row, principal, effects = landing
  grant(db, principal)
  assert act(db, principal, "ready")["state"] == "ready"
  assert effects == [("ready", SHA, {"repo": ITEM["repo"], "pr_id": "PR_7", "actor_id": 42})]


@pytest.mark.parametrize("case,reason", [
  ("stale_head", "NOT_REVIEWED"), ("stale_base", "BASE_MOVED"), ("needs_you", "NOT_REVIEWED"),
  ("superseded", "NOT_REVIEWED"), ("failing_checks", "CHECKS_NOT_GREEN"), ("no_checks", "CHECKS_NOT_GREEN"),
  ("checks_of_another_head", "CHECKS_NOT_GREEN"), ("other_author", "NOT_OWN_PULL"), ("other_org", "NO_GRANT"), ("other_account", "ACCOUNT_CHANGED"),
  ("not_author_role", "NOT_OWN_PULL")])
def test_the_card_is_still_needed_unless_every_condition_holds(landing, monkeypatch, case, reason):
  db, row, principal, effects = landing
  grant(db, principal)
  if case == "stale_head":
    all_clear(db, row, {**RECEIPT, "head_sha": NEW})
  elif case == "stale_base":
    monkeypatch.setattr(reviews, "base_head", lambda *args: "f" * 40)
  elif case == "needs_you":
    all_clear(db, row, {**RECEIPT, "state": "needs_you"})
  elif case == "superseded":
    later = {**RECEIPT, "id": "receipt-2", "state": "needs_you"}
    all_clear(db, row, independent_reviews=[RECEIPT, later])
  elif case == "failing_checks":
    failing = {**CHECKS, "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]}}
    monkeypatch.setattr(reviews, "pull_checks", lambda *args: failing)
  elif case == "no_checks":
    monkeypatch.setattr(reviews, "pull_checks", lambda *args: {
      **CHECKS, "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]}})
  elif case == "checks_of_another_head":
    monkeypatch.setattr(reviews, "pull_checks", lambda *args: {**CHECKS, "headRefOid": NEW})
  elif case == "other_author":
    monkeypatch.setattr(reviews, "current_pull", lambda *args: (REPO, {**PULL, "user": {"id": 7}}))
  elif case == "other_org":
    db.query(models.StandingPullGrant).delete()
    db.commit()
    grant(db, principal, "mobius-os")
  elif case == "other_account":
    monkeypatch.setattr(reviews, "read", lambda *args: {"id": 99, "login": "someone-else"})
  elif case == "not_author_role":
    row.targets_json = [{**row.targets_json[0], "role": "reviewer"}]
    db.commit()
  error = refused(act, db, principal, "merge")
  assert (error.status_code, error.detail) == (403, getattr(standing.grants, reason))
  assert effects == [] and uses(db) == []


def test_the_pinned_identities_are_the_ones_the_guarded_paths_compare(landing):
  db, row, principal, effects = landing
  grant(db, principal)
  act(db, principal, "merge")
  act(db, principal, "ready")
  target = {"repo": ITEM["repo"], "pr_id": "PR_7"}
  merge_identity, _actor = routes.direct_merge.merge_identity(None, None, target, "squash")
  assert effects[0][2] == merge_identity
  assert effects[1][2] == routes.pull_status.status_identity({**target, "actor_id": 42})


@pytest.mark.parametrize("change", ["evidence", "stopped"])
def test_evidence_changing_or_the_run_stopping_mid_flight_sends_nothing(landing, monkeypatch, change):
  db, row, principal, effects = landing
  grant(db, principal)

  async def merge(gh, cwd, body, authorize, db_, owner_id, **kwargs):
    if change == "evidence":  # a new reviewer registered for this head resets the item
      all_clear(db, row, state="reviewing")
    else:
      # The owner pressed Stop on this review; the conversation itself is still running.
      row.outcomes_json = {**row.outcomes_json, routes.REVIEW_STOP_KEY: {"state": "requested"}}
      db.commit()
    authorize()

  monkeypatch.setattr(routes.direct_merge, "merge_exact_pull", merge)
  error = refused(act, db, principal, "merge")
  assert error.detail == (standing.grants.NOT_REVIEWED if change == "evidence"
                          else "This review was stopped. No new action was started.")
  assert [use.state for use in uses(db)] == ["refused"]


def test_revoking_the_grant_stops_the_next_action_and_one_already_under_way(landing, monkeypatch):
  db, row, principal, effects = landing
  saved = grant(db, principal)

  async def merge(gh, cwd, body, authorize, db_, owner_id, **kwargs):
    standing.revoke_grant(saved["id"], db, principal)  # the owner turns it off mid-flight
    authorize()

  monkeypatch.setattr(routes.direct_merge, "merge_exact_pull", merge)
  assert refused(act, db, principal, "merge").status_code == 403
  assert [use.state for use in uses(db)] == ["refused"]
  assert refused(act, db, principal, "ready").status_code == 403
  assert standing.list_grants(db, owner_session(principal))["grants"] == []


def test_an_unconfirmed_use_is_never_repeated(landing, monkeypatch):
  db, row, principal, effects = landing
  grant(db, principal)

  async def lost(*args, **kwargs):
    raise HTTPException(502, {"code": "merge_unconfirmed", "message": "GitHub may have merged it."})

  monkeypatch.setattr(routes.direct_merge, "merge_exact_pull", lost)
  assert refused(act, db, principal, "merge").status_code == 502
  assert [use.state for use in uses(db)] == ["unconfirmed"]
  error = refused(act, db, principal, "merge")
  assert error.status_code == 409 and "nothing was sent again" in error.detail
  assert len(uses(db)) == 1


def test_only_the_owners_own_session_creates_a_grant(landing):
  db, row, principal, effects = landing
  agent = principal  # the top-level conversation's own bearer
  helper = replace(principal, delegation_id="helper-1")
  app = Principal(owner=principal.owner, app_id=1)
  for caller in (agent, helper, app):
    error = refused(lambda: asyncio.run(standing.create_grant(
      standing.GrantRequest(repo_owner="example"), db, caller)))
    assert error.status_code == 403
  assert db.query(models.StandingPullGrant).count() == 0
  # An agent may narrow authority: revoking is open to it.
  saved = grant(db, principal)
  assert standing.revoke_grant(saved["id"], db, agent) == {"revoked": saved["id"]}
  assert refused(standing.revoke_grant, saved["id"], db, helper).status_code == 403


def test_a_helper_cannot_spend_the_grant(landing):
  db, row, principal, effects = landing
  grant(db, principal)
  assert refused(act, db, replace(principal, delegation_id="helper-1"), "merge").status_code == 403
  assert effects == []


def test_a_new_account_replaces_the_grant_rather_than_widening_it(landing, monkeypatch):
  db, row, principal, effects = landing
  first = grant(db, principal)
  monkeypatch.setattr(reviews, "read", lambda *args: {"id": 99, "login": "someone-else"})
  second = grant(db, principal)
  assert second["id"] != first["id"] and second["account"] == "someone-else"
  assert [g["id"] for g in standing.list_grants(db, owner_session(principal))["grants"]] == [second["id"]]


# -- Repair push --------------------------------------------------------------

def push(db, principal, attempt):
  return act(db, principal, "repair-push", attempt_id=attempt["id"])


def test_a_repair_push_needs_the_card_without_a_review_of_the_head_it_replaces(proposed, monkeypatch):
  db, row, principal, attempt, pushes = proposed
  own_takeover(db, row)
  monkeypatch.setattr(reviews, "current_pull", lambda *args: (REPO, OWN_PULL))
  monkeypatch.setattr(reviews, "read", lambda *args: ACCOUNT)
  grant(db, principal)
  error = refused(push, db, principal, attempt)
  assert error.status_code == 403 and "approval card" in error.detail
  assert pushes == [] and uses(db) == []


@pytest.mark.parametrize("evidence", ["review", "queue_removal"])
def test_a_grant_pushes_a_repair_of_a_reviewed_or_queue_removed_head(proposed, monkeypatch, evidence):
  db, row, principal, attempt, pushes = proposed
  own_takeover(db, row)
  monkeypatch.setattr(reviews, "current_pull", lambda *args: (REPO, OWN_PULL))
  monkeypatch.setattr(reviews, "read", lambda *args: ACCOUNT)
  item = dict(row.outcomes_json[reviews.key(ITEM)])
  if evidence == "review":
    item["independent_reviews"] = [{**RECEIPT, "state": "needs_you", "tests_passed": False}]
  else:
    item.update(head_sha=SHA, queue_removal={"head_sha": SHA, "removed_event_id": "removed-1"})
  reviews.save_outcome(db, row, reviews.key(ITEM), item)
  saved = grant(db, principal)
  answer = push(db, principal, attempt)
  assert pushes == [1]
  assert answer["repair"]["state"] == "pushed" and answer["repair"]["pushed_by"] == "standing_grant"
  assert answer["repair"]["chat_approval"]["grant_id"] == saved["id"]
  [use] = uses(db)
  assert (use.action, use.state) == ("repair-push", "done")
  assert use.evidence_json["pushes"] == NEW
  # The pushed head is not reviewed: the grant cannot merge it.
  assert refused(act, db, principal, "merge", head_sha=NEW).detail == standing.grants.NOT_REVIEWED


def test_the_brief_and_skill_name_the_standing_path_and_who_creates_it(setup, monkeypatch):
  from pathlib import Path
  _db, row, _principal = takeover(setup, monkeypatch)
  brief = " ".join(reviews.brief(row).split())
  assert "/api/github/pulls/standing-approval" in brief and "approval card for that exact action" in brief
  skill = Path(__file__).resolve().parents[1] / "scripts" / "seed-skills" / "github-workflows.md"
  text = " ".join(skill.read_text().split())
  assert "`/api/github/pulls/standing-approval`" in text
  assert "Only the owner's own signed-in session creates it" in text
  assert "DELETE /api/github/standing-grants/<id>" in text
