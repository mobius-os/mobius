"""The owner's standing approval for their own reviewed pull requests.

Merging, opening a draft for review and pushing a repair normally need the
owner's tap or their approval card for that exact action. An owner who has
decided in advance that their own pull requests may land once an independent
review clears them records that decision here, from their own session in
Settings: one grant per GitHub organization, naming the GitHub account
connected at that moment. Agents can read and revoke a grant, never create or
widen one (routes/standing_pull_grants.py).

While a grant stands, it counts as the exact-action approval only for a pull
request of a "Finish it for me" review run the calling top-level conversation
owns, and only when, on facts read right before the write:

- the PR is in the grant's organization, its author is the connected account,
  and that account is still the one the grant and the run name;
- for a merge or opening for review, the run holds a server-recorded
  independent all-clear receipt for the PR's exact current head and base (the
  base is the target branch's live tip), and for a merge the head's checks
  have all passed;
- for a repair push, the head it replaces has a server-recorded independent
  receipt for its exact head and base, or the merge queue confirmed removing
  it, and the repair's tests passed. The pushed head needs its own all-clear
  before the grant can merge it.

Everything else (another person's PR, another organization, a stale review,
failing or missing checks, any other action) still needs the card. The action
itself runs through the same guarded path as the owner's button, so exact head
pinning, changed-head refusal, the unconfirmed-write stop and the cross-run
fences all still apply. Each use is saved before its write and settled with
GitHub's answer, so the owner can see what was done under the grant.
"""

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import contribution_review_runs as reviews, models
from app.timeutil import now_naive_utc

ACTIONS = ("merge", "ready", "repair-push")

NO_GRANT = ("No standing approval covers this pull request. Ask the owner with the approval card "
            "(/api/github/pulls/status-approval) instead.")
NOT_REVIEWED = ("This exact head and base has no independent all-clear in this review run, so the standing "
                "approval does not cover it. Get a fresh independent review, or ask with the approval card.")
NOT_REVIEWED_PREDECESSOR = ("The head this repair replaces has no independent review of its exact head and base "
                            "and no confirmed merge-queue removal, so the standing approval does not cover the push. "
                            "Ask with the approval card.")
BASE_MOVED = ("The target branch moved since the independent review, so the standing approval does not cover this "
              "version. Get a fresh independent review against the new base.")
CHECKS_NOT_GREEN = ("The pull request's checks have not all passed, so the standing approval does not cover the "
                    "merge. Wait for them, or ask with the approval card.")
NOT_OWN_PULL = ("The standing approval covers only pull requests the connected GitHub account authored. "
                "Ask with the approval card.")
ACCOUNT_CHANGED = ("The connected GitHub account is not the one the standing approval names. The owner can "
                   "allow it again in Settings; until then ask with the approval card.")
EARLIER_UNSETTLED = ("An earlier standing-approval attempt of this exact action has no confirmed result. "
                     "Check the pull request on GitHub read-only; nothing was sent again.")
REVOKED = "The owner turned off the standing approval. Nothing was sent."


def repo_owner(repo: str) -> str:
  return repo.split("/", 1)[0].lower()


def active_grants(db: Session, owner_id: int) -> list[models.StandingPullGrant]:
  return (db.query(models.StandingPullGrant)
          .filter_by(owner_id=owner_id, revoked_at=None)
          .order_by(models.StandingPullGrant.created_at).all())


def grant_for(db: Session, owner_id: int, repo: str) -> models.StandingPullGrant:
  """The standing grant covering this repository's organization, or a 403."""
  grant = (db.query(models.StandingPullGrant)
           .filter_by(owner_id=owner_id, repo_owner=repo_owner(repo), revoked_at=None).first())
  if grant is None:
    raise HTTPException(403, NO_GRANT)
  return grant


def require_standing(db: Session, grant_id: str) -> None:
  """Re-read the grant right before a write: revoking it wins over an action already under way."""
  grant = db.query(models.StandingPullGrant).populate_existing().filter_by(id=grant_id).first()
  if grant is None or grant.revoked_at is not None:
    raise HTTPException(403, REVOKED)


def all_clear_receipt(item: dict, target: dict) -> dict:
  """The independent all-clear receipt behind this item's all-clear outcome for the exact head and base.

  The outcome endpoint admits an all-clear only with such a receipt (require_independent_clear);
  this re-proves it from the saved run, and that a later verdict of the same reviewer has not
  superseded it.
  """
  # A private receipt (a review-only revision's) is never action evidence.
  receipts = item.get("independent_reviews", [])
  receipt = next((r for r in receipts if r.get("id") == item.get("independent_receipt_id")
                  and not reviews.is_private_review(r)), None)
  latest = next((r for r in reversed(receipts)
                 if receipt and r.get("delegation_id") == receipt.get("delegation_id")), None)
  if (item.get("state") != "all_clear" or item.get("head_sha") != target["head_sha"]
      or receipt is None or latest is not receipt
      or receipt.get("state") != "all_clear" or receipt.get("tests_passed") is not True
      or receipt.get("head_sha") != target["head_sha"] or receipt.get("base_sha") != target["base_sha"]):
    raise HTTPException(403, NOT_REVIEWED)
  return receipt


def repair_evidence(item: dict, target: dict, attempt: dict) -> dict:
  """Why the head a proposed repair replaces needed it: an independent receipt for that exact head and
  base, or the merge queue's confirmed removal of it."""
  if attempt.get("tests_passed") is not True or attempt.get("from_sha") != target["head_sha"]:
    raise HTTPException(403, NOT_REVIEWED_PREDECESSOR)
  receipt = next((r for r in reversed(item.get("independent_reviews", []))
                  if r.get("head_sha") == target["head_sha"] and r.get("base_sha") == target["base_sha"]
                  and not reviews.is_private_review(r)), None)
  if receipt is not None:
    return {"independent_receipt_id": receipt["id"], "verdict": receipt.get("state"),
            "base_sha": receipt["base_sha"], "attempt_id": attempt["id"], "pushes": attempt["head_sha"]}
  if item.get("queue_removal") and item.get("head_sha") == target["head_sha"]:
    return {"queue_removal_sha256": reviews.queue_removal_fingerprint(item),
            "attempt_id": attempt["id"], "pushes": attempt["head_sha"]}
  raise HTTPException(403, NOT_REVIEWED_PREDECESSOR)


def require_own_pull(grant: models.StandingPullGrant, row, original: dict, live: dict) -> None:
  """The live PR is in the grant's organization and authored by the account the grant and the run name."""
  if str(live["actor_id"]) != grant.actor_id or row.github_actor_id != grant.actor_id:
    raise HTTPException(403, ACCOUNT_CHANGED)
  if (original.get("role") != "author" or str(live["author_id"]) != grant.actor_id
      or repo_owner(live["repo"]) != grant.repo_owner):
    raise HTTPException(403, NOT_OWN_PULL)


def require_green(checks: dict, head_sha: str) -> None:
  """Every check on the head has passed: unlike the owner's own merge, none registered yet is not enough."""
  if checks.get("headRefOid") != head_sha:
    raise HTTPException(403, CHECKS_NOT_GREEN)
  commits = (checks.get("commits") or {}).get("nodes") or []
  rollup = (commits[0].get("commit") or {}).get("statusCheckRollup") if len(commits) == 1 else None
  if not rollup or rollup.get("state") != "SUCCESS":
    raise HTTPException(403, CHECKS_NOT_GREEN)


def record_use(db: Session, grant: models.StandingPullGrant, principal, row, action: str,
               repo: str, number: int, head_sha: str, evidence: dict) -> models.StandingPullGrantUse:
  """Save the use before its write; refuse while an earlier use of this exact action is unsettled.

  The lookup and insert are not one statement: two simultaneous calls are fenced by the
  guarded paths themselves (the merge attempt key, repair arming). A use a crash left
  `applying` keeps fencing that head under the grant; the owner's card still works.
  """
  earlier = db.query(models.StandingPullGrantUse.id).filter(
    models.StandingPullGrantUse.owner_id == grant.owner_id, models.StandingPullGrantUse.action == action,
    models.StandingPullGrantUse.repo == repo.lower(), models.StandingPullGrantUse.number == number,
    models.StandingPullGrantUse.head_sha == head_sha,
    models.StandingPullGrantUse.state.in_(("applying", "unconfirmed"))).first()
  if earlier is not None:
    raise HTTPException(409, EARLIER_UNSETTLED)
  use = models.StandingPullGrantUse(grant_id=grant.id, owner_id=grant.owner_id, chat_id=principal.chat_id,
    review_run_id=row.id, action=action, repo=repo.lower(), number=number, head_sha=head_sha,
    evidence_json=evidence, state="applying")
  db.add(use)
  db.commit()
  return use


def settle_use(db: Session, use: models.StandingPullGrantUse, state: str, detail: str | None = None) -> None:
  use.state, use.detail, use.settled_at = state, detail, now_naive_utc()
  db.commit()


def view(grant: models.StandingPullGrant) -> dict:
  return {"id": grant.id, "repo_owner": grant.repo_owner, "account": grant.actor_login,
          "created_at": grant.created_at.isoformat() + "Z"}


def use_view(use: models.StandingPullGrantUse) -> dict:
  return {"id": use.id, "action": use.action, "repo": use.repo, "number": use.number,
          "head_sha": use.head_sha, "state": use.state, "detail": use.detail,
          "created_at": use.created_at.isoformat() + "Z"}
