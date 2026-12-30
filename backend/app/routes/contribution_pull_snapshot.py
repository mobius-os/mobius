"""A read-only decision snapshot of one pull request, answered by the platform's own rules.

``GET /api/github/pulls/snapshot`` says what an agent needs before a public
step on a pull request: GitHub's state, the merge guard's own refusal for the
live head, whether a message the owner typed may be cited for it in the calling
chat, merge attempts already saved, the review runs, jobs and approvals that
name it, and one guidance line. Each answer comes from the function the guarded
routes call. Nothing is written to GitHub, the database or any approval, and no
approval is spent. A read that fails, or a fact that cannot be settled, is named
in ``unknown`` instead of guessed; no GitHub error text is passed on.
"""
import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Text, cast, or_
from sqlalchemy.orm import Session

from app import contribution_direct_merge as direct_merge, contribution_pr_facts as pr_facts
from app import contribution_pr_machine as machine, contribution_pull_status as pull_status
from app import contribution_review_merge_actions as merge_actions, contribution_review_runs as reviews
from app import agent_work_claims, models, owner_input_requests
from app.config import get_settings
from app.database import get_db
from app.deps import Principal, get_principal, refuse_app_agent, require_account_owner
from app.routes import contribution_reviews as routes

router = APIRouter(tags=["contribution-reviews"])

GUIDANCE = " This line is guidance and grants no approval; the guarded routes decide."
POLICY = "Möbius agents' review policy, not a platform refusal"
PENDING_ROLLUPS = ("PENDING", "EXPECTED")
# The chat status actions whose request is the pull request itself, so the live head can be tested against a card.
HEAD_ACTIONS = tuple(name for name, model in routes.CHAT_STATUS_MODELS.items()
                     if model in (routes.PullStatusChange, routes.DirectMerge))
MERGE_METHODS = (None, "squash", "merge", "rebase")
OID = re.compile(r"[0-9a-f]{40}")
# Required checks and the merge queue, which the guarded routes' own reads do not carry.
CHECK_DETAIL = (
  "query($id:ID!){node(id:$id){... on PullRequest {"
  "autoMergeRequest{enabledAt} mergeQueueEntry{position state} "
  "timelineItems(last:10, itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT]){nodes{... on RemovedFromMergeQueueEvent{createdAt reason}}} "
  "baseRef{refUpdateRule{requiredStatusCheckContexts} rules(first:100){totalCount nodes{parameters{"
  "... on RequiredStatusChecksParameters{requiredStatusChecks{context}}}}}} "
  "commits(last:1){nodes{commit{oid statusCheckRollup{state contexts(first:100){totalCount nodes{__typename "
  "... on CheckRun{name status conclusion isRequired(pullRequestId:$id)} "
  "... on StatusContext{context state isRequired(pullRequestId:$id)}}}}}}}}}}")
GROUPS = ("passed", "failed", "running", "skipped")


def clause(refusal: str) -> str:
  """A rule's own refusal inside a longer sentence, without its full stop."""
  return refusal.rstrip(".")


def short(sha) -> str:
  return sha[:12] if isinstance(sha, str) and sha else "unknown"


# ---------------------------------------------------------------- GitHub

def _graphql(gh, cwd, query: str, pr_id: str) -> dict:
  result = json.loads(gh(cwd, "api", "graphql", "-f", f"query={query}", "-f", f"id={pr_id}").stdout)
  node = (result.get("data") or {}).get("node") if isinstance(result, dict) else None
  if not isinstance(node, dict) or result.get("errors"):
    raise ValueError("GitHub returned no pull request")
  return node


def _group(node: dict) -> tuple[str | None, str]:
  if node.get("__typename") == "CheckRun":
    if node.get("status") != "COMPLETED":
      return node.get("name"), "running"
    conclusion = node.get("conclusion")
    return node.get("name"), ("passed" if conclusion == "SUCCESS" else "skipped"
                              if conclusion in ("SKIPPED", "NEUTRAL") else "failed")
  state = node.get("state")
  return node.get("context"), ("passed" if state == "SUCCESS" else "failed" if state in ("FAILURE", "ERROR")
                               else "running")


def _checks(node: dict, head: str) -> tuple[dict, list[str]]:
  """Required checks by outcome and counts of the others, with what could not be read."""
  unknown = []
  commit = ((node.get("commits") or {}).get("nodes") or [{}])[-1].get("commit") or {}
  rollup = commit.get("statusCheckRollup") or {}
  contexts = rollup.get("contexts") or {"totalCount": 0, "nodes": []}
  nodes = [item for item in contexts.get("nodes") or [] if isinstance(item, dict)]
  if commit.get("oid") not in (None, head):
    unknown.append("the checks GitHub returned belong to another commit")
  if (contexts.get("totalCount") or 0) > len(nodes):
    unknown.append("more than 100 checks exist and not all were read")
  # Two checks that share a name come from different workflows, so the worst outcome counts.
  rank = {"failed": 0, "running": 1, "passed": 2, "skipped": 3}
  worst = {}
  for item in nodes:
    name, group = _group(item)
    key = (name, item.get("isRequired") is True)
    if isinstance(name, str) and (key not in worst or rank[group] < rank[worst[key]]):
      worst[key] = group
  required = {group: sorted(name for (name, needed), found in worst.items() if needed and found == group)
              for group in GROUPS}
  other = {group: sum(1 for (_, needed), found in worst.items() if not needed and found == group) for group in GROUPS}
  base = node.get("baseRef") or {}
  rules = base.get("rules")
  if "refUpdateRule" not in base or not isinstance(rules, dict) or rules.get("totalCount", 0) > len(rules.get("nodes") or []):
    required["not_reported"] = None
    unknown.append("the base branch's required-check list is not readable, so required checks that have not "
                   "reported yet cannot be named")
  else:
    named = set(((base.get("refUpdateRule") or {}).get("requiredStatusCheckContexts")) or [])
    named |= {check.get("context") for rule in rules.get("nodes") or []
              for check in ((rule or {}).get("parameters") or {}).get("requiredStatusChecks") or []}
    required["not_reported"] = sorted(name for name in named if isinstance(name, str) and (name, True) not in worst)
  return {"rollup": rollup.get("state"), "required": required, "other": other}, unknown


def _queue(node: dict, checks: dict, target: dict) -> dict:
  entry = node.get("mergeQueueEntry") if isinstance(node.get("mergeQueueEntry"), dict) else {}
  removals = [item for item in (node.get("timelineItems") or {}).get("nodes") or [] if isinstance(item, dict)]
  return {"enabled": checks.get("isMergeQueueEnabled") if isinstance(checks.get("isMergeQueueEnabled"), bool) else None,
          "in_queue": reviews.queue_entry(checks, target) is not None, "position": entry.get("position"),
          "last_removal": ({"at": removals[-1].get("createdAt"), "reason": removals[-1].get("reason")}
                           if removals else None)}


def read_github(gh, cwd, name: str, number: int) -> dict:
  """GitHub's side, through the guarded routes' own reads; raises pr_facts.READ_FAILURES when the pull request
  cannot be read. A later read that fails is named in ``unknown``."""
  actor = direct_merge._read_object(gh, cwd, "user")
  repo = direct_merge._read_object(gh, cwd, f"repos/{name}")
  pull = direct_merge._read_object(gh, cwd, f"repos/{name}/pulls/{number}")
  head = (pull.get("head") or {}).get("sha")
  if not isinstance(head, str) or not OID.fullmatch(head):
    raise ValueError("GitHub returned no head commit")
  found = {"actor": actor, "repo": repo, "pull": pull, "head": head, "unknown": []}
  if pr_facts.lifecycle_of(pull) not in ("open", "draft"):
    return found
  body = routes.PullIdentity(repo=name, number=number, head_sha=head)
  target = direct_merge._merge_target(gh, cwd, body, repo, pull)
  checks = reviews.pull_checks(gh, cwd, target)
  facts = pr_facts.read_facts(gh, cwd, target, repo, pull, actor_id=actor.get("id"),
                              actor_login=str(actor.get("login") or ""), job=None, checks=checks)
  found.update(body=body, target=target, checks=checks, facts=facts)
  try:
    detail = _graphql(gh, cwd, CHECK_DETAIL, target["pr_id"])
    found["check_groups"], unknown = _checks(detail, head)
    found["unknown"] += unknown
    found["queue"] = _queue(detail, checks, target)
    found["auto_merge"] = detail.get("autoMergeRequest") is not None
  except pr_facts.READ_FAILURES:
    found["unknown"].append("GitHub's check and merge-queue detail could not be read")
  try:
    compare = direct_merge._read_object(gh, cwd, f"repos/{target['repo']}/compare/{target['base_sha']}...{head}")
    found["behind_by"], found["ahead_by"] = int(compare["behind_by"]), int(compare["ahead_by"])
  except (*pr_facts.READ_FAILURES, KeyError, TypeError):
    found["unknown"].append("GitHub could not compare the head with its base branch")
  return found


def github_view(found: dict, facts: dict | None) -> dict:
  """GitHub's side for display; ``facts`` are the PR machine's, with the agent job, when the pull request is open."""
  pull, actor, head = found["pull"], found["actor"], found["head"]
  checks = found.get("checks") or {}
  author = (pull.get("user") or {}).get("login")
  view = {
    "title": pull.get("title"), "url": pull.get("html_url"), "state": pr_facts.lifecycle_of(pull),
    "author": author, "viewer": actor.get("login"), "own": pr_facts.authored_by(pull, actor.get("id")),
    "head": {"sha": head, "ref": (pull.get("head") or {}).get("ref")},
    "base": {"ref": (pull.get("base") or {}).get("ref"), "sha": (found.get("target") or {}).get("base_sha")},
    "behind_by": found.get("behind_by"), "ahead_by": found.get("ahead_by"),
    "merge_commit": pull.get("merge_commit_sha") if pull.get("merged") else None,
    "mergeable": checks.get("mergeable"), "merge_state": checks.get("mergeStateStatus"),
    "review_decision": checks.get("reviewDecision"), "auto_merge": found.get("auto_merge"),
    "merge_queue": found.get("queue"), "checks": found.get("check_groups"),
  }
  if facts is not None:
    standing = machine.decide(facts)
    view["standing"] = {"headline": standing["headline"], "approved_by": standing["approved_by"],
                        "changes_from": standing["changes_from"]}
  return view


# ---------------------------------------------------------------- Möbius records

def _names(name: str, found: dict | None) -> set[str]:
  """The repository as asked and as GitHub spells it now: a renamed one answers to both."""
  return {name.lower(), *([str(found["repo"].get("full_name") or "").lower()] if found else [])} - {""}


def _original(row, names, number) -> dict:
  """The run's selected target for this pull request."""
  return next(t for t in row.targets_json if t.get("number") == number and t["repo"].lower() in names)


def _run_entry(db, row, names, number) -> tuple[dict, list[dict]]:
  """One review run naming the pull request, from the run view and job lookup the routes use, and its
  independent reviewers' verdicts in the order the run recorded them."""
  original = _original(row, names, number)
  saved = (row.outcomes_json or {}).get(reviews.key(original), {})
  view = routes._run_view(db, row)
  item = next(i for i in view["items"] if reviews.key(i) == reviews.key(original))
  try:
    target, chain = reviews.effective_target(row, original), None
  except HTTPException as exc:
    target, chain = None, str(exc.detail)
  job = routes._run_job(db, row, original["repo"], number, name_holder=True)
  proposal = saved.get("verdict_proposal") if isinstance(saved.get("verdict_proposal"), dict) else None
  receipts = [r for r in saved.get("independent_reviews") or [] if isinstance(r, dict) and not reviews.is_private_review(r)]
  accepted = None
  if target is not None:
    try:
      accepted = routes._all_clear_receipt(saved, target)["id"]
    except HTTPException:
      accepted = None
  entry = {
    "id": row.id, "mode": row.mode, "chat_id": row.chat_id, "created_at": view["created_at"],
    "run_state": view["state"], "execution_state": view.get("execution_state"), "item_state": item.get("state"),
    "stopped": routes._review_stop_requested(row), "merge_attempted": reviews.merge_attempted(saved),
    "head_sha": target and target["head_sha"], "base_ref": original.get("base_ref"),
    "base_sha": target and target["base_sha"], "receipt_blocker": chain,
    "job": job and {"state": job["state"]},
    "release": f"POST {reviews.run_endpoint(row)}/release" if job else None,
    "verdict": proposal and {"event": proposal.get("event"), "state": proposal.get("state")},
  }
  reviewed = [{"run_id": row.id, "run_mode": row.mode, "state": r.get("state"), "head_sha": r.get("head_sha"),
               "base_sha": r.get("base_sha"), "tests_passed": r.get("tests_passed") is True,
               "accepted": accepted is not None and r.get("id") == accepted, "turn": r.get("review_run_id")}
              for r in receipts]
  return entry, reviewed


def _run_ended(db, row, entry, saved) -> str | None:
  """Why the review_merge run can no longer reach its own merge, by what this Möbius recorded, or None."""
  chat = db.get(models.Chat, row.chat_id)
  if chat is None or chat.deleted_at is not None:
    return "Its conversation is gone."
  try:
    routes._owner_decision_authority(db, row)  # not stopped, and the app that started it still has GitHub access
  except HTTPException as exc:
    return str(exc.detail)
  if not routes._frozen_model_matches(row.options_json or {}, chat):
    return "Its conversation's model choice changed, so it cannot continue."
  if entry["merge_attempted"]:
    return "It already attempted a merge."
  if entry["job"] and entry["job"]["state"] == "stalled":
    return "Nothing is working on it any more."
  # An approval GitHub confirmed leaves the item with its chat, which only has to continue the merge.
  if entry["item_state"] in ("reviewing", "all_clear") or reviews.approved_merge_waiting(row, saved):
    return reviews.public_merge_blocker(row, saved) if saved.get("state") == "all_clear" else None
  return reviews.public_merge_blocker(row, saved) or f"Its last result is {entry['item_state']}."


async def _run_merge_refusal(db, owner_id, row, entry, names, found) -> str | None:
  """Why the review_merge run would not merge the live head itself now, or None: its own state, then what
  merge_reviewed_target and arm_merge refuse (the account, the pinned base, GitHub's rules and the PR machine's
  readiness with its own job left out, another chat's claim, and a public attempt that may still land)."""
  original = _original(row, names, found["body"].number)
  ended = _run_ended(db, row, entry, (row.outcomes_json or {}).get(reviews.key(original)) or {})
  if ended:
    return ended
  if str(found["actor"].get("id") or "") != row.github_actor_id:
    return merge_actions.ACCOUNT_CHANGED
  target = {**found["target"], **reviews.effective_target(row, original)}
  claim = db.query(models.AgentWorkClaim).filter_by(
    owner_id=owner_id, work_key=agent_work_claims.clean_work_key(reviews.merge_work_key(target)), released_at=None).first()
  if claim and (claim.completed_at is not None or claim.owner_chat_id != row.chat_id):
    return "Another conversation holds this exact merge, or already finished it."
  try:
    reviews.require_public_transition_clear(db, row, target)
    await asyncio.to_thread(reviews.current_pull, routes._gh, _cwd(), target)  # unsettled: read-only (GitHub repository and pull request)
    await asyncio.to_thread(reviews.assert_current_base, routes._gh, _cwd(), target)  # unsettled: read-only (GitHub pull request and target base)
  except pr_facts.READ_FAILURES as exc:
    return str(exc.detail) if isinstance(exc, HTTPException) else "Its pinned version could not be checked on GitHub."
  job = routes._pr_job(db, owner_id, target["repo"], target["number"], exclude_run_id=row.id, app_id=row.app_id)
  refusal = await merge_actions._merge_refusal(routes._gh, _cwd(), row, target, found["repo"], found["pull"],
                                               found["checks"], job)
  if refusal:
    return refusal
  chat, last = routes._chat_and_last_run(db, row)
  if (last and last.status == "running") or routes._has_next_move(db, chat):
    return None
  return "Nothing will continue its conversation by itself, so the owner has to continue the merge there."


def _merge_attempts(db, owner_id, target) -> list[dict]:
  """The saved merge attempts of this exact head the guarded merges look for before sending one."""
  attempts = []
  saved = reviews.saved_merge_attempt(db, owner_id, target)
  if saved:
    run_id, chat_id, item = saved
    attempts.append({"source": f"review run {run_id}", "chat_id": chat_id, "state": item.get("state") or "attempted",
                     "pending": item.get("head_sha") == target["head_sha"] and reviews.merge_pending(item)})
  direct = reviews.unconfirmed_direct_merge(db, owner_id, target)
  if direct:
    attempts.append({"source": "one-tap merge", "chat_id": None, "state": direct.state, "pending": True})
  return attempts


def _cited_conditions(db, principal, action, found) -> None:
  """Raise what the status-approval routes refuse on a message typed in the principal's chat for this action now."""
  facts = {"actor_id": found["actor"].get("id"), "author_id": (found["pull"].get("user") or {}).get("id"),
           "base_sha": found["target"]["base_sha"], "checks": found["checks"]}
  routes._check_cited_facts(facts, routes._run_evidence(db, principal, found["body"]), action, found["head"])


def _cited(db, principal, found) -> dict:
  """Whether a message the owner typed in the calling chat may approve a merge or opening for review now,
  by the checks the status-approval routes make on it."""
  answers = {}
  for action in routes.CITED_CONDITIONED:
    try:
      routes._chat_status_actor(db, principal, action)
      _cited_conditions(db, principal, action, found)
      answers[action] = {"may_cite": True, "why": None}
    except HTTPException as exc:
      answers[action] = {"may_cite": False, "why": str(exc.detail)}
  return answers


def _ready_refusal(facts, pull, body) -> str | None:
  """What the guarded ready action refuses on these facts: the PR machine, then the change's own check."""
  change = pull_status.CHANGES["ready"]
  blocker = machine.action_blocker(facts, change.machine_action)
  if blocker or change.already(pull):
    return blocker or None
  try:
    change.check(facts, pull, body)
  except HTTPException as exc:
    return str(exc.detail)
  return None


def _pinned(rows, names, number) -> dict:
  """(action, head) of the verdict and repair-push cards the runs' saved proposals and attempts could carry, keyed
  by the identity the platform pins on each card (verdict_identity, repair_identity)."""
  pinned = {}
  for row in rows:
    saved = (row.outcomes_json or {}).get(reviews.key(_original(row, names, number))) or {}
    proposal = saved.get("verdict_proposal")
    if isinstance(proposal, dict):
      pinned[json.dumps(routes.verdict_identity(row, proposal), sort_keys=True)] = ("verdict", proposal.get("head_sha"))
    for attempt in saved.get("repair_attempts") or []:
      if isinstance(attempt, dict) and {"id", "head_sha", "diff_sha256"} <= attempt.keys():
        pinned[json.dumps(routes.repair_identity(row, attempt), sort_keys=True)] = ("repair-push", attempt.get("from_sha"))
  return pinned


def _card_head(spec, names, number, live_head, pinned) -> tuple[str | None, bool | None, str | None]:
  """(action, whether it is for the live head, merge method) of one approval; None where the request does not
  say."""
  binding = spec.get("platform_status")
  key = str(spec.get("work_key") or "")
  if binding:
    action, head = pinned.get(json.dumps(spec.get("github_identity"), sort_keys=True), (None, None))
    if action:
      return action, None if head is None or live_head is None else head == live_head, None
    if live_head:
      for action in HEAD_ACTIONS:
        for method in (MERGE_METHODS if action == "merge" else (None,)):
          for repo in names | {str((spec.get("github_identity") or {}).get("repo") or "")} - {""}:
            fields = {"repo": repo, "number": number, "head_sha": live_head, **({"method": method} if method else {})}
            body = routes.CHAT_STATUS_MODELS[action](**fields)
            if routes._chat_status_binding(SimpleNamespace(action=action), body) == binding:
              return action, True, method
    return None, None, None
  segments = key.split(":")
  action = segments[-1] if re.fullmatch(r"[a-z][a-z-]{0,31}", segments[-1]) else None
  head = next((segment for segment in segments if OID.fullmatch(segment)), None)
  return action, (None if head is None or live_head is None else head == live_head), None


def _card_status(row, spec) -> str:
  if row.status == "open":
    return "waiting for the owner"
  if row.status == "withdrawn":
    return "withdrawn"
  if row.answered_by not in owner_input_requests.OWNER_APPROVERS or row.answered_revision != row.revision:
    return "answered, but not a current answer by the owner"
  selected = (row.answer_json or {}).get("selected") or []
  if not spec.get("platform_status"):
    # Its options are the asking agent's own, so which one means yes is that chat's judgement.
    return f"the owner chose option {', '.join(selected)}" if selected else "answered without an option chosen"
  if not routes.status_approval_answered(row, spec["platform_status"]):
    return "declined"
  # Apply spends a card only while nothing is saved on its outcome.
  return "approved, already used" if row.outcome_json is not None else "approved"


def _card_refusal(db, owner, row, action, method, found) -> str | None:
  """Why applying an approved status card for the live head would be refused now, by apply's own checks on its
  chat, claim and cited message, and for a merge or status change the method, account and message conditions on
  what GitHub reports now. A message's checks still running are its last reason, so nothing else is behind it."""
  chat = db.get(models.Chat, row.chat_id)
  if chat is None or chat.deleted_at is not None:
    return "The originating conversation is no longer live."
  # A card for an older head does not say its action.
  if chat.created_by_app_id is not None and action is not None and action not in routes.APP_CHAT_ACTIONS:
    return routes.APP_CHAT_REFUSED
  if not {"work_key", "acquisition"} <= set(row.spec_json or {}):
    return "This status approval names no work claim, so apply cannot accept it."
  released = routes.status_approval_released(db, owner.id, row)
  if released:
    return released
  by_message = row.answered_by == owner_input_requests.OWNER_MESSAGE_ANSWER
  # Apply runs in the card's own chat, whichever chat reads this snapshot.
  applier = Principal(owner=owner, app_id=None, chat_id=row.chat_id)
  try:
    if by_message:
      cited = (row.answer_json or {}).get("owner_message")
      if not isinstance(cited, dict):
        return "This approval keeps no record of the message that gave it."
      routes._recheck_owner_message(db, applier, cited)
    set_card = routes.pull_set_approval.step_card(row)
    if set_card is not None and found and "body" in found:
      # A step a set card approved: apply refuses once that card no longer covers it.
      routes.pull_set_approval.require_step(db, row.chat_id, set_card["id"], found["body"].repo, found["body"].number,
                                            ((row.spec_json or {}).get("github_identity") or {}).get("actor_id"))
    if not found or "target" not in found or action not in HEAD_ACTIONS:
      return None
    target, identity = found["target"], (row.spec_json or {}).get("github_identity")
    if action == "merge":
      sent = direct_merge._method_to_send(method, found["repo"], found["checks"])
      if identity != direct_merge.pinned_identity(target, sent, found["actor"]):
        return direct_merge.IDENTITY_CHANGED
    elif identity != pull_status.status_identity({**target, "actor_id": found["actor"].get("id")}):
      return pull_status.IDENTITY_CHANGED
    if by_message and action in routes.CITED_CONDITIONED:
      _cited_conditions(db, applier, action, found)
  except HTTPException as exc:
    return str(exc.detail)
  return None


def _approvals(db, owner, names, number, found, pinned) -> list[dict]:
  """Approval cards the platform links to this pull request (owner_input_requests.request_links), oldest first."""
  request = models.OwnerInputRequest
  spec = cast(request.spec_json, Text)
  rows = db.query(request).filter(or_(spec.like(f"%#{number}%"), spec.like(f"%:pr:{number}%"))).order_by(
    request.created_at, request.id).all()
  live_head = found and found["head"]
  cards = []
  for row in rows:
    saved = row.spec_json or {}
    linked = {link["label"].lower() for link in owner_input_requests.request_links(saved)}
    if owner_input_requests.request_kind(saved) != "approval" or not any(f"{n}#{number}" in linked for n in names):
      continue
    action, for_live_head, method = _card_head(saved, names, number, live_head, pinned)
    status, status_card = _card_status(row, saved), bool(saved.get("platform_status"))
    refusal = (_card_refusal(db, owner, row, action, method, found)
               if status_card and status in ("approved", "waiting for the owner") else None)
    cards.append({"id": row.id, "chat_id": row.chat_id, "kind": "status card" if status_card else "approval card",
                  "action": action,
                  # A status card's words are the platform's; an ordinary card's are the asking agent's.
                  "asks": saved.get("prompt") if status_card else None, "status": status, "refusal": refusal,
                  "by_message": row.answered_by == owner_input_requests.OWNER_MESSAGE_ANSWER,
                  "live_head": for_live_head, "at": row.created_at.isoformat() + "Z"})
  return cards


def _waits_for_checks(found, facts, refusal) -> bool:
  """Whether only checks still running explain the merge guard's refusal: none has failed, GitHub reports a merge
  state that running checks produce (BLOCKED while a required one runs, UNSTABLE for others, CLEAN while the rollup
  is pending), and the same guard accepts the head once those checks count as passed. Anything else is a block."""
  groups, checks = found.get("check_groups"), found["checks"]
  if not refusal or not groups or groups["rollup"] not in PENDING_ROLLUPS:
    return False
  if groups["required"]["failed"] or groups["other"]["failed"]:
    return False
  running_required = groups["required"]["running"] or groups["required"]["not_reported"]
  state = checks.get("mergeStateStatus")
  if not (state in ("UNSTABLE", "CLEAN") or (state == "BLOCKED" and running_required)):
    return False
  passed = {**checks, "mergeStateStatus": "CLEAN",
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}}
  return direct_merge.merge_refusal(found["target"], found["repo"], found["pull"], passed, facts) is None


def _turn_order(db, reviewed) -> list[dict]:
  """Independent reviews ordered by when each reviewer's turn finished, when every receipt names a stored turn that
  has ended; otherwise in the order the runs recorded them (run start, then each run's own order)."""
  turns = {run.id: run.ended_at for run in db.query(models.ChatRun).filter(
    models.ChatRun.id.in_({r["turn"] for r in reviewed if r["turn"]})).all()}
  if not all(turns.get(review["turn"]) for review in reviewed):
    return reviewed
  return sorted(reviewed, key=lambda review: turns[review["turn"]])


def _cwd() -> Path:
  return Path(get_settings().data_dir) / "platform"


# ---------------------------------------------------------------- the snapshot

async def snapshot(db: Session, principal: Principal, name: str, number: int) -> dict:
  value = {"schema": 2, "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "repo": name.lower(), "number": number, "unknown": [], "github": None, "merge": None,
           "ready": None, "cited_message": None, "merge_attempts": []}
  found = None
  try:
    found = await asyncio.to_thread(read_github, routes._gh, _cwd(), name, number)  # unsettled: read-only (GitHub account, repository, pull request, checks, base tip and comparison)
  except pr_facts.READ_FAILURES:
    value["unknown"].append("GitHub could not be read for this pull request; check that GitHub is connected "
                            "and the pull request exists")
  owner_id = principal.owner.id
  names = _names(name, found)
  live_head = found and found["head"]
  facts = None
  if found and "facts" in found:
    # The job a chat-approved merge or status change asks about, so the merge guard answers as it would for one.
    facts = {**found["facts"], "job": routes.chat_status_pr_job(db, owner_id, name, number)}
  if found:
    value["github"] = github_view(found, facts)
    value["unknown"] += found["unknown"]
    if value["github"]["state"] == "unknown":
      value["unknown"].append("GitHub reported a pull-request state this snapshot cannot read")
  if facts:
    target, checks = found["target"], found["checks"]
    refusal = direct_merge.merge_refusal(target, found["repo"], found["pull"], checks, facts)
    value["merge"] = {"refusal": refusal, "waits_for_checks": _waits_for_checks(found, facts, refusal)}
    if facts["lifecycle"] == "draft":
      value["ready"] = {"refusal": _ready_refusal(facts, found["pull"], found["body"])}
    value["cited_message"] = _cited(db, principal, found)
    value["merge_attempts"] = _merge_attempts(db, owner_id, target)
    for unread, words in ((facts["readComplete"] is False, "more than 100 writers reviewed and not every standing "
                           "opinion was read"),
                          (facts["mergeable"] == "unknown" or checks.get("mergeStateStatus") == "UNKNOWN",
                           "GitHub has not finished computing mergeability")):
      if unread:
        value["unknown"].append(words)
  runs, reviewed = [], []
  rows = sorted({row.id: row for repo in names for row in reviews.runs_naming_pull(db, owner_id, repo, number)}.values(),
                key=lambda row: (row.created_at, row.id))
  for row in rows:
    entry, receipts = _run_entry(db, row, names, number)
    if facts and row.mode == "review_merge" and entry["head_sha"] == live_head:
      entry["merge_refusal"] = await _run_merge_refusal(db, owner_id, row, entry, names, found)
    runs.append(entry)
    reviewed += receipts
  value["runs"] = runs
  # The newest review of the live head, else the newest of any head.
  value["reviews"] = reviewed = _turn_order(db, reviewed)
  value["review"] = next((r for r in reversed(reviewed) if r["head_sha"] == live_head), reviewed[-1] if reviewed else None)
  value["respond_chats"] = list({chat["chat_id"]: {"chat_id": chat["chat_id"], "state": chat["state"]}
                                 for repo in names for chat in routes._respond_chats(db, None, pull=(repo, number))}.values())
  value["approvals"] = _approvals(db, principal.owner, names, number, found, _pinned(rows, names, number))
  value["next_step"] = next_step(value)
  return value


@router.get("/api/github/pulls/snapshot")
async def pull_snapshot(repo: str = Query(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=256),
                        number: int = Query(ge=1), db: Session = Depends(get_db),
                        principal: Principal = Depends(get_principal)):
  """The pull request's decision snapshot for the owner or the owner's agent; it reads and never writes."""
  routes._authorize_context(db, None, principal)
  require_account_owner(principal)
  refuse_app_agent(principal, "read a pull-request snapshot")
  return await snapshot(db, principal, repo, number)


# ---------------------------------------------------------------- the next step

def _card_words(value, action, what, head) -> str | None:
  """A status card for this action on the live head that apply would accept, or one already open for the owner.

  Only status cards count: apply spends nothing else, and an ordinary card's options are its agent's own. While
  the step is to wait for checks, an approval refused only until they pass still counts."""
  usable = {None, routes.CITED_CHECKS_NOT_GREEN} if action == "merge" and value["merge"]["waits_for_checks"] else {None}
  cards = [card for card in value["approvals"] if card["kind"] == "status card" and card["action"] == action
           and card["live_head"] and card["refusal"] in usable]
  approved = [card for card in cards if card["status"] == "approved"]
  waiting = [card for card in cards if card["status"] == "waiting for the owner"]
  if approved:
    return (f"approval {approved[-1]['id']} approves {what} head {short(head)}, and only its own chat "
            f"({approved[-1]['chat_id']}) can apply it")
  if waiting:
    return (f"{what} head {short(head)} waits on approval {waiting[-1]['id']}, already open for the owner in chat "
            f"{waiting[-1]['chat_id']}, so do not ask again")
  return None


def _verdict_waits(value, head) -> str | None:
  """A review run's proposed approval of the live head that only the owner can submit, already waiting for them."""
  waiting = [run for run in value["runs"] if run["head_sha"] == head and not run["stopped"]
             and run["verdict"] == {"event": "APPROVE", "state": "proposed"}]
  if not waiting:
    return None
  return (f"review run {waiting[-1]['id']}'s proposed approval waits for the owner to submit it in Contribute, "
          "so do not ask again")


def _review_problem(review, head, base) -> str | None:
  """Why the newest independent review is not an all-clear of the live head on the live base, or None."""
  if review is None:
    return f"no independent review is recorded in this Möbius, so head {short(head)} needs one"
  if review["head_sha"] != head:
    return (f"the newest independent review covers {short(review['head_sha'])} but the head is now {short(head)}, "
            "so the live head needs a fresh review")
  if review["state"] != "all_clear" or not review["tests_passed"]:
    return f"the newest independent review of this head says {review['state']}, so address it and review again"
  if base and review["base_sha"] != base:
    return (f"the independent all-clear of this head was made against base {short(review['base_sha'])} and the base "
            f"is now {short(base)}, so it needs a fresh independent review against the new base")
  return None


def next_step(value) -> str:
  if value["unknown"]:
    return "Unknown: " + "; ".join(value["unknown"]) + ". Read again before any public step." + GUIDANCE
  github = value["github"]
  state, head = github["state"], github["head"]["sha"]
  if state == "merged":
    return f"Nothing to do: merged from head {short(head)}." + GUIDANCE
  if state == "closed":
    return "Closed without merging; reopening it is the owner's decision." + GUIDANCE
  if github["merge_queue"]["in_queue"]:
    return "In the merge queue; let it run and do not enqueue or merge again." + GUIDANCE
  attempts = value["merge_attempts"]
  pending = [attempt for attempt in attempts if attempt["pending"]]
  if pending:
    return (f"A merge of head {short(head)} was already sent ({pending[-1]['source']}) and its result is "
            f"{pending[-1]['state']}; observe it read-only and never send it again." + GUIDANCE)
  blockers = [f"{attempt['source']} already attempted a merge of head {short(head)}, and no guarded route merges "
              "that head again" for attempt in attempts]
  merge = value["merge"]
  if state == "open" and github["auto_merge"] and not blockers:
    waiting = f" (now: {clause(merge['refusal'])})" if merge["refusal"] else ""
    return (f"Auto-merge is on: GitHub merges head {short(head)} on its own once its requirements pass{waiting}; "
            "nothing needs sending, so do not merge it another way meanwhile." + GUIDANCE)
  if state == "draft":
    ready = value["ready"]["refusal"]
    blockers.append("it is a draft, and " + (f"the guarded ready action refuses it: {clause(ready)}" if ready else
                                             _card_words(value, "ready", "marking ready", head)
                                             or "marking it ready needs the owner's approval"))
  elif merge["refusal"] and not merge["waits_for_checks"]:
    blockers.append(f"the merge guard refuses it: {clause(merge['refusal'])}")
    waits = _verdict_waits(value, head)
    blockers += [waits] if waits else []
  if blockers:
    return "Blocked: " + "; ".join(blockers) + "." + GUIDANCE
  # A review_merge run that can still merge does so on its own all-clear, with no approval card.
  merging = [run for run in value["runs"] if "merge_refusal" in run and run["merge_refusal"] is None]
  if merging:
    run = merging[-1]
    approval = (f"review run {run['id']} merges head {short(head)} on its own all-clear once its chat "
                f"({run['chat_id']}) reports it")
  else:
    cited = value["cited_message"]["merge"]
    approval = _card_words(value, "merge", "merging", head) or _verdict_waits(value, head) or (
      f"merging head {short(head)} needs the owner's approval card, or a message the owner typed in this chat: "
      + ("one may approve it here" if cited["may_cite"] else f"a cited message is refused here ({clause(cited['why'])})"))
  problem = None if merging else _review_problem(value["review"], head, github["base"]["sha"])
  if problem:
    return f"Review first ({POLICY}): {problem}; then {approval}." + GUIDANCE
  if merge["waits_for_checks"]:
    checks = github["checks"]
    names = checks["required"]["running"] + (checks["required"]["not_reported"] or []) or ["checks that are not required"]
    return f"Wait for checks ({', '.join(names)}); then {approval}." + GUIDANCE
  return f"Ready: the merge guard accepts head {short(head)} now; {approval}." + GUIDANCE
