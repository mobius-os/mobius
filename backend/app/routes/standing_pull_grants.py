"""The owner's standing approval for their own reviewed pull requests (app/standing_pull_grants.py).

The owner creates a grant from their own session in Settings; an agent bearer,
an app token and a shared-browser guest are refused. The owner or their own
top-level agent may revoke one. A top-level conversation that owns a "Finish it
for me" review run spends the grant through /api/github/pulls/standing-approval
in place of an approval card, only when every condition the grant states holds
on facts read right before the write.
"""
import asyncio
import re
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session

from app import chat_queue, contribution_review_runs as reviews, models, settled, standing_pull_grants as grants
from app import contribution_direct_merge as direct_merge
from app.config import get_settings
from app.database import get_db
from app.deps import (Principal, get_agent_run_principal, get_principal, reject_cross_site,
                      require_account_owner, require_account_owner_control)
from app.routes import contribution_reviews as routes
from app.timeutil import now_naive_utc

router = APIRouter(tags=["github-standing-grants"])

RECENT_USES = 20


class GrantRequest(BaseModel):
  model_config = ConfigDict(extra="forbid")
  repo_owner: str = Field(min_length=1, max_length=39)

  @field_validator("repo_owner")
  @classmethod
  def github_name(cls, value):
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", value):
      raise ValueError("Name a GitHub organization or user, such as mobius-os.")
    return value.lower()


class StandingPull(routes.PullIdentity):
  """A merge or opening for review of one exact PR head in a review run this conversation owns."""
  model_config = ConfigDict(extra="forbid")
  run_id: str = Field(min_length=1, max_length=64)


class StandingIntent(BaseModel):
  model_config = ConfigDict(extra="forbid")
  action: Literal["merge", "ready", "repair-push"]
  payload: dict


def _require_owner_session(principal: Principal) -> None:
  """The owner's own signed-in session: never an agent, an app, a helper or a guest."""
  require_account_owner_control(principal)
  if principal.scope != "owner" or principal.app_id is not None:
    raise HTTPException(403, "Only you can allow this, from Settings.")
  routes._require_owner_hands(principal, "Only you can allow this, from Settings. An agent cannot grant itself approval.")


def _cwd() -> Path:
  return Path(get_settings().data_dir) / "platform"


@router.get("/api/github/standing-grants")
def list_grants(db: Session = Depends(get_db), principal: Principal = Depends(get_principal)):
  require_account_owner(principal)
  uses = (db.query(models.StandingPullGrantUse).filter_by(owner_id=principal.owner.id)
          .order_by(models.StandingPullGrantUse.created_at.desc()).limit(RECENT_USES).all())
  return {"grants": [grants.view(g) for g in grants.active_grants(db, principal.owner.id)],
          "uses": [grants.use_view(u) for u in uses]}


@router.post("/api/github/standing-grants", dependencies=[Depends(reject_cross_site)])
async def create_grant(body: GrantRequest, db: Session = Depends(get_db),
                       principal: Principal = Depends(get_principal)):
  """Allow agents to land the owner's own reviewed PRs in one organization, as the account connected now."""
  _require_owner_session(principal)
  try:
    actor = await asyncio.to_thread(reviews.read, routes._gh, _cwd(), "user")
  except (HTTPException, *direct_merge._READ_FAILURES) as exc:
    raise HTTPException(409, "Connect GitHub in Settings first.") from exc
  if not isinstance(actor, dict) or not actor.get("id") or not actor.get("login"):
    raise HTTPException(409, "Connect GitHub in Settings first.")

  def save() -> dict:
    for existing in grants.active_grants(db, principal.owner.id):
      if existing.repo_owner == body.repo_owner:
        if existing.actor_id == str(actor["id"]):
          return grants.view(existing)
        # Another account was connected since: the old grant no longer names the owner's account.
        existing.revoked_at = now_naive_utc()
    grant = models.StandingPullGrant(owner_id=principal.owner.id, repo_owner=body.repo_owner,
                                     actor_id=str(actor["id"]), actor_login=str(actor["login"]))
    db.add(grant)
    db.commit()
    return grants.view(grant)

  async with chat_queue.get_transition_lock(f"standing-grant:{principal.owner.id}"):
    return await settled.run_settled(save)


@router.delete("/api/github/standing-grants/{grant_id}", dependencies=[Depends(reject_cross_site)])
def revoke_grant(grant_id: str, db: Session = Depends(get_db), principal: Principal = Depends(get_principal)):
  """Turn a standing grant off. Narrowing authority is open to the owner's own top-level agent too."""
  require_account_owner_control(principal)
  grant = db.query(models.StandingPullGrant).filter_by(id=grant_id, owner_id=principal.owner.id).first()
  if grant is None:
    raise HTTPException(404, "No such standing approval.")
  if grant.revoked_at is None:
    grant.revoked_at = now_naive_utc()
    db.commit()
  return {"revoked": grant.id}


def _read_live(gh, cwd, target: dict, action: str) -> dict:
  """GitHub now: the connected account, the PR's author and organization, its target-branch tip,
  and for a merge its checks and the identity the merge path pins."""
  try:
    actor = reviews.read(gh, cwd, "user")
    repo, pull = reviews.current_pull(gh, cwd, target)
    base_tip = reviews.base_head(gh, cwd, target["repo"], target["base_ref"])
  except direct_merge._READ_FAILURES as exc:
    raise HTTPException(404, direct_merge.UNREADABLE) from exc
  if not isinstance(actor, dict) or not actor.get("id"):
    raise HTTPException(404, direct_merge.UNREADABLE)
  name = repo.get("full_name") or target["repo"]
  live = {"actor_id": actor["id"], "author_id": (pull.get("user") or {}).get("id"), "repo": name,
          "base_tip": base_tip, "identity": {"repo": name, "pr_id": pull.get("node_id"), "actor_id": actor["id"]}}
  if action == "merge":
    checks = reviews.pull_checks(gh, cwd, {**target, "pr_id": pull.get("node_id")})
    live["checks"] = checks
    live["identity"]["method"] = direct_merge._method_to_send(None, repo, checks)
  return live


def _evidence(row, body, action: str) -> tuple[dict, dict, dict, dict | None]:
  """From the saved run: the PR as the grant names it, its effective target, the evidence, and the repair."""
  original = next((t for t in row.targets_json if reviews.key(t) == reviews.key(body.model_dump())), None)
  if original is None:
    raise HTTPException(409, "This PR is not named in the review run.")
  item = (row.outcomes_json or {}).get(reviews.key(original), {})
  if action == "repair-push":
    _original, target, attempt = routes._proposed_repair(row, routes._repair_decision(body))
    return original, target, grants.repair_evidence(item, target, attempt), attempt
  target = routes._target(row, body)
  receipt = grants.all_clear_receipt(item, target)
  return original, target, {"independent_receipt_id": receipt["id"], "base_sha": receipt["base_sha"]}, None


@router.post("/api/github/pulls/standing-approval", dependencies=[Depends(reject_cross_site)])
async def act_under_standing_grant(intent: StandingIntent, db: Session = Depends(get_db),
                                   principal: Principal = Depends(get_agent_run_principal)):
  """Merge, open for review or push a repair of the owner's own PR under their standing grant.

  The payload is the review run's id with the exact PR head (and `attempt_id`
  for a repair push). 403 names the unmet condition: ask with the approval card
  then. Otherwise the answer is the guarded path's own, with the saved use.
  """
  routes._chat_status_actor(db, principal)
  model = routes.ChatRepairPush if intent.action == "repair-push" else StandingPull
  try:
    body = model.model_validate(intent.payload)
  except ValueError as exc:
    raise HTTPException(422, str(exc)) from exc
  row = routes._chat_run(db, principal, body.run_id)
  grant = grants.grant_for(db, principal.owner.id, body.repo)
  original, target, evidence, attempt = _evidence(row, body, intent.action)
  if intent.action != "repair-push":
    reviews.require_public_transition_clear(db, row, target)
    routes._require_ready_attempt_resolved((row.outcomes_json or {}).get(reviews.key(original), {}), target)
  live = await asyncio.to_thread(_read_live, routes._gh, _cwd(), target, intent.action)  # unsettled: read-only (GitHub account, pull request, base tip and checks)
  grants.require_own_pull(grant, row, original, live)
  if intent.action != "repair-push" and live["base_tip"] != evidence["base_sha"]:
    raise HTTPException(403, grants.BASE_MOVED)
  if intent.action == "merge":
    grants.require_green(live["checks"], body.head_sha)
  grant_id = grant.id

  def authorize():
    """Right before the write: the conversation, the grant and the saved evidence all still stand."""
    routes._chat_status_actor(db, principal)
    grants.require_standing(db, grant_id)
    if intent.action == "repair-push":
      # Receipts and removals are append-only history, and the push path re-proves the proposal itself.
      return
    routes._parent(db, row, principal)  # the run is live and not stopped; refreshes it
    if _evidence(row, body, intent.action)[2] != evidence:
      raise HTTPException(409, "The review evidence changed. Nothing was sent.")

  authorize()
  use = grants.record_use(db, grant, principal, row, intent.action, body.repo, body.number, body.head_sha, evidence)
  approval = {"source": "standing_grant", "chat_id": principal.chat_id, "grant_id": grant_id, "use_id": use.id}
  if intent.action == "repair-push":
    action_body, identity = body, routes.repair_identity(row, attempt)
  elif intent.action == "merge":
    action_body, identity = routes.DirectMerge(repo=body.repo, number=body.number, head_sha=body.head_sha), live["identity"]
  else:
    action_body = routes.PullStatusChange(repo=body.repo, number=body.number, head_sha=body.head_sha)
    identity = live["identity"]
  try:
    answer = await routes._apply_chat_action(db, principal, approval, intent.action, action_body, identity, authorize,
      expected_base_sha=evidence.get("base_sha") if intent.action == "merge" else None)
  except HTTPException as exc:
    detail = exc.detail.get("message") if isinstance(exc.detail, dict) else str(exc.detail)
    grants.settle_use(db, use, "unconfirmed" if exc.status_code == 502 else "refused", detail)
    raise
  except BaseException:
    grants.settle_use(db, use, "unconfirmed", "The request ended before GitHub's answer was read.")
    raise
  if intent.action == "repair-push":
    pushed = (answer.get("repair") or {}).get("state")
    state = {"pushed": "done", "push_unknown": "unconfirmed"}.get(pushed, "refused")
    grants.settle_use(db, use, state, answer.get("blocked"))
  else:
    grants.settle_use(db, use, "done", answer.get("state"))
  return {**answer, "standing_grant": {"grant_id": grant_id, "use_id": use.id}}
