#!/usr/bin/env python3
"""Read-only decision snapshot of one GitHub pull request.

Prints, dated, what an agent needs before any public step on a pull request:
its state, head and base, how far it is behind its base branch, mergeability,
writers' change requests still standing,
required checks grouped by outcome, merge-queue position or last removal, the
newest independent review this Möbius recorded and whether it still covers the
live head (a Contribute self-check is shown but never counts as that review),
merge attempts already saved for the head, the approvals recorded here for the
pull request and whether each still applies to the live head, and one guidance
line naming what may happen next or what blocks it.

The next-step line is guidance only: it grants no approval, and when a read
failed or a fact is indeterminate it says unknown instead of guessing. The
guarded routes re-check everything themselves before any public action.

Reads: one GraphQL query for the pull request (plus one small compare query
while it is open), the Möbius database opened read-only, and the Contribute
ledger files. Nothing is written to GitHub, the database, the ledger or any
approval. No API error text is included in output.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

OID = re.compile(r"[0-9a-f]{40}\Z")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
TIMEOUT_SECONDS = 30
DEFAULT_DB = Path("/data/db/ultimate.db")
GUIDANCE = " This line is guidance and grants no approval."

QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  viewer { login }
  repository(owner: $owner, name: $name) {
    nameWithOwner
    defaultBranchRef { name }
    mergeQueue { id }
    pullRequest(number: $number) {
      id number title url state isDraft author { login }
      headRefName headRefOid baseRefName
      mergeable mergeStateStatus reviewDecision
      latestOpinionatedReviews(first: 100, writersOnly: true) {
        totalCount nodes { state author { login __typename } commit { oid } }
      }
      mergeCommit { oid } mergedAt closedAt
      isInMergeQueue mergeQueueEntry { position state enqueuedAt }
      autoMergeRequest { enabledAt }
      baseRef {
        target { oid }
        refUpdateRule { requiredStatusCheckContexts }
        rules(first: 100) { totalCount nodes { parameters {
          ... on RequiredStatusChecksParameters { requiredStatusChecks { context } }
        } } }
      }
      timelineItems(last: 10, itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT]) {
        nodes {
          __typename
          ... on AddedToMergeQueueEvent { createdAt }
          ... on RemovedFromMergeQueueEvent { createdAt reason }
        }
      }
      commits(last: 1) { nodes { commit { oid statusCheckRollup { state contexts(first: 100) {
        totalCount
        nodes {
          __typename
          ... on CheckRun { name status conclusion isRequired(pullRequestNumber: $number) }
          ... on StatusContext { context state isRequired(pullRequestNumber: $number) }
        }
      } } } } }
    }
  }
}
"""
COMPARE_QUERY = """
query($owner: String!, $name: String!, $ref: String!, $head: String!) {
  repository(owner: $owner, name: $name) {
    ref(qualifiedName: $ref) { target { oid } compare(headRef: $head) { behindBy aheadBy } }
  }
}
"""

# Check outcomes, as GitHub counts them for a required check: skipped and
# neutral satisfy it, cancelled and stale do not.
PASSED = {"SUCCESS"}
SKIPPED = {"SKIPPED", "NEUTRAL"}
FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "CANCELLED", "STALE"}
GROUPS = ("passed", "failed", "running", "skipped", "never_ran")
# The constants and rules below mirror the platform; backend/tests/test_pr_snapshot.py
# pins each against the platform module it names.
# The run-level mark Stop and release save (REVIEW_STOP_KEY in
# app/routes/contribution_reviews.py): the run's grant is over.
RUN_STOP_KEY = "_review_stop"
# Facts the same pull request later proved about a saved review-run merge
# attempt (contribution_review_runs.MERGE_SETTLEMENTS).
MERGE_SETTLEMENTS = ("head_moved", "pr_merged", "pr_closed_unmerged")
# Item states that mean a review run saved a merge attempt (merge_attempted).
MERGE_ATTEMPT_STATES = {"merging", "merge_unknown", "queued", "merged"}
# A receipt with this purpose is never action evidence (contribution_review_runs.PRIVATE_REVIEW).
PRIVATE_REVIEW = "private_review"
# Who may have answered an approval (owner_input_requests.OWNER_APPROVERS).
OWNER_APPROVERS = ("owner", "owner_message")
# Chat status approvals whose binding hashes only the pull-request identity
# (and a merge method), so the live head can be tested against it. Mirrors
# `_chat_status_binding` in app/routes/contribution_reviews.py; a test pins it.
HASHABLE_ACTIONS = ("merge", "ready", "draft", "close")
MERGE_METHODS = (None, "squash", "merge", "rebase")
# The publication approval work key the contributing skill documents:
# github:contribution:<record-id>:<action>:<reviewed-head>.
CONTRIBUTION_APPROVAL_KEY = re.compile(r"github:contribution:([A-Za-z0-9_.-]+):([a-z0-9_.-]+):([0-9a-f]{40})\Z")
# An unconfirmed one-tap merge stops fencing its head this long after it was
# armed (contribution_review_runs.MERGE_DISPATCH_WINDOW_SECONDS).
MERGE_DISPATCH_WINDOW_SECONDS = 3600
# The run modes whose own accepted all-clear may merge (the review route's
# `row.mode == "review_merge" and body.state == "all_clear"`). A takeover
# (review_fix_merge) never merges: its all-clear only readies the owner's own
# Merge. A test pins it against the platform source.
MERGING_MODES = ("review_merge",)
TAKEOVER_ACTION = "propose repairs; the owner merges"
# Chat status approvals: the request key prefix the platform saves them under
# (ask_chat_status_approval in app/routes/contribution_reviews.py).
STATUS_KEY_PREFIX = "pr-status-"


class ReadError(Exception):
  """A read failed; the message is safe for display."""


def short(sha):
  return sha[:12] if isinstance(sha, str) and sha else "unknown"


# ---------------------------------------------------------------- GitHub

def graphql(query, **variables):
  command = ["gh", "api", "graphql", "-f", "query=" + query]
  for name, value in variables.items():
    command += ["-F" if isinstance(value, int) else "-f", f"{name}={value}"]
  try:
    process = subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
  except (OSError, subprocess.TimeoutExpired) as exc:
    raise ReadError("could not reach GitHub") from exc
  if process.returncode:
    raise ReadError("GitHub refused the read; verify access")
  try:
    return json.loads(process.stdout)["data"]
  except (ValueError, LookupError, TypeError) as exc:
    raise ReadError("GitHub returned an unreadable response") from exc


def required_contexts(base):
  """Names the base branch requires, from its protection and its rulesets; None when either is unreadable.

  `refUpdateRule` is null only when the branch has no protection rule. `branchProtectionRule`
  is also null for an account that may not administer the repository.
  """
  rules = base.get("rules")
  if "refUpdateRule" not in base or rules is None or rules["totalCount"] > len(rules["nodes"]):
    return None
  protection = base["refUpdateRule"] or {"requiredStatusCheckContexts": []}
  from_rules = [check["context"] for rule in rules["nodes"]
                for check in (rule.get("parameters") or {}).get("requiredStatusChecks") or []]
  return sorted({*(protection["requiredStatusCheckContexts"] or []), *from_rules})


def change_requests(reviews, author):
  """Writers whose standing opinion on GitHub asks for changes, at any commit, as the review run's merge reads it.

  Mirrors the PR machine (contribution_pr_machine.derive and not_ready_to_merge on
  contribution_pr_facts.opinions; a test pins it): each writer's latest opinionated
  review, bots and the author left out, and a request of an older commit still stands.
  """
  names = {}
  for node in reviews:
    if not isinstance(node, dict) or not node.get("state"):
      continue
    user = node.get("author") or {}
    login = user.get("login") or "ghost"
    if user.get("__typename") == "Bot" or login.lower() == str(author or "").lower():
      continue
    if node["state"] == "CHANGES_REQUESTED":
      names[login.lower()] = login
  return list(names.values())


def read_pull(repo, number):
  owner, name = repo.split("/")
  data = graphql(QUERY, owner=owner, name=name, number=number)
  try:
    repository = data["repository"]
    pull = repository["pullRequest"]
    if not isinstance(pull, dict):
      raise ReadError("GitHub found no such pull request, or it is not visible to this account")
    head = pull["headRefOid"]
    if not isinstance(head, str) or not OID.fullmatch(head):
      raise ReadError("GitHub returned no valid head commit")
    if pull["state"] not in ("OPEN", "CLOSED", "MERGED") or type(pull["isDraft"]) is not bool:
      raise ReadError("GitHub returned an unreadable pull-request state")
    state = {"OPEN": "draft" if pull["isDraft"] else "open", "CLOSED": "closed", "MERGED": "merged"}[pull["state"]]
    commit = (pull["commits"]["nodes"] or [{}])[-1].get("commit") or {}
    contexts = (commit.get("statusCheckRollup") or {}).get("contexts") or {"totalCount": 0, "nodes": []}
    required = required_contexts(pull["baseRef"] or {})
    entry = pull["mergeQueueEntry"]
    events = [node for node in pull["timelineItems"]["nodes"] if isinstance(node, dict)]
    removals = [node for node in events if node.get("__typename") == "RemovedFromMergeQueueEvent"]
    opinions = pull["latestOpinionatedReviews"]
    author = (pull["author"] or {}).get("login")
    facts = {
      "canonical_repo": repository["nameWithOwner"],
      "viewer": (data.get("viewer") or {}).get("login"),
      "pr_id": pull["id"], "title": pull["title"], "url": pull["url"], "state": state,
      "author": author,
      "head": {"sha": head, "ref": pull["headRefName"]},
      "checks_commit": commit.get("oid"),
      "base": {"ref": pull["baseRefName"], "sha": ((pull["baseRef"] or {}).get("target") or {}).get("oid")},
      "base_is_default": pull["baseRefName"] == (repository["defaultBranchRef"] or {}).get("name"),
      "default_has_queue": repository["mergeQueue"] is not None,
      "mergeable": pull["mergeable"], "merge_state": pull["mergeStateStatus"],
      "github_review_decision": pull["reviewDecision"],
      # None when more writers reviewed than were read.
      "changes_requested_by": (change_requests(opinions["nodes"] or [], author)
                               if opinions["totalCount"] <= len(opinions["nodes"] or []) else None),
      "merge_commit": (pull["mergeCommit"] or {}).get("oid"),
      "merged_at": pull["mergedAt"], "closed_at": pull["closedAt"],
      "auto_merge": pull["autoMergeRequest"] is not None,
      "merge_queue": {
        "in_queue": pull["isInMergeQueue"] is True,
        "position": entry.get("position") if isinstance(entry, dict) else None,
        "state": entry.get("state") if isinstance(entry, dict) else None,
        "enqueued_at": entry.get("enqueuedAt") if isinstance(entry, dict) else None,
        "last_removal": ({"at": removals[-1].get("createdAt"), "reason": removals[-1].get("reason")}
                         if removals else None),
      },
      "required_contexts": required,
      "check_nodes": contexts["nodes"] or [],
      "check_total": contexts["totalCount"],
      # GitHub's overall state across every check on the head; None when none registered.
      "check_rollup": (commit.get("statusCheckRollup") or {}).get("state"),
    }
  except ReadError:
    raise
  except (LookupError, TypeError, AttributeError) as exc:
    raise ReadError("GitHub returned an unreadable pull-request response") from exc
  return facts


def read_behind(repo, base_ref, head):
  owner, name = repo.split("/")
  data = graphql(COMPARE_QUERY, owner=owner, name=name, ref="refs/heads/" + base_ref, head=head)
  try:
    compare = data["repository"]["ref"]["compare"]
    behind, ahead = compare["behindBy"], compare["aheadBy"]
    base_sha = data["repository"]["ref"]["target"]["oid"]
  except (LookupError, TypeError) as exc:
    raise ReadError("GitHub could not compare the head with its base branch") from exc
  if type(behind) is not int or type(ahead) is not int:
    raise ReadError("GitHub could not compare the head with its base branch")
  return {"behind_by": behind, "ahead_by": ahead, "base_sha": base_sha}


def group_checks(nodes, total, required_contexts):
  """Required checks by outcome, plus counts for the rest. `complete` is False when not all were read."""
  required = {group: set() for group in GROUPS}
  other = {group: 0 for group in GROUPS if group != "never_ran"}
  # GitHub already drops the attempt a re-run replaced. Two checks that still share
  # a name come from different workflows, so the worst outcome counts.
  rank = {"failed": 0, "running": 1, "passed": 2, "skipped": 3}
  best = {}
  for node in nodes:
    if not isinstance(node, dict):
      continue
    if node.get("__typename") == "CheckRun":
      name, status, conclusion = node.get("name"), node.get("status"), node.get("conclusion")
      group = ("running" if status != "COMPLETED" else "passed" if conclusion in PASSED
               else "skipped" if conclusion in SKIPPED else "failed")
    else:
      name, state = node.get("context"), node.get("state")
      group = "passed" if state == "SUCCESS" else "failed" if state in ("FAILURE", "ERROR") else "running"
    if not isinstance(name, str):
      continue
    # GitHub's own word for this check: another source's check with a required
    # name does not satisfy the requirement.
    key = (name, node.get("isRequired") is True)
    if key not in best or rank[group] < rank[best[key]]:
      best[key] = group
  for (name, is_required), group in best.items():
    if is_required:
      required[group].add(name)
    else:
      other[group] += 1
  required_known = required_contexts is not None
  if required_known:
    required["never_ran"] = {name for name in required_contexts if (name, True) not in best}
  return {
    "required": {group: sorted(names) for group, names in required.items()},
    "required_list_readable": required_known,
    "other": other,
    "complete": isinstance(total, int) and total <= len(nodes),
  }


# ---------------------------------------------------------------- Möbius records

def database_path(explicit):
  if explicit:
    return Path(explicit)
  url = os.environ.get("DATABASE_URL", "")
  if url.startswith("sqlite:///"):
    return Path(url[len("sqlite:///"):])
  return DEFAULT_DB


def connect_read_only(path):
  if not path.is_file():
    raise ReadError("the Möbius database is not readable here")
  return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)


def contribute_ledger(con):
  row = con.execute("SELECT id FROM apps WHERE slug = 'contribute' AND deleted_at IS NULL ORDER BY id LIMIT 1").fetchone()
  return Path("/data/apps") / str(row[0]) / "contributions" if row else None


def ledger_records(ledger, repos, number):
  """Contribute records for this pull request, newest version of each record id.

  Nothing indexes the ledger by pull request, so every record file is read, but
  only one whose raw bytes name this number and a repository is decoded and parsed.
  """
  if ledger is None or not ledger.is_dir():
    return []
  needle = re.compile(rb'"number":\s*%d\b' % number)
  names = [repo.encode() for repo in repos]
  chosen = {}
  for path in ledger.glob("*.json"):
    try:
      data = path.read_bytes()
    except OSError:
      continue
    if not needle.search(data) or not any(name in data.lower() for name in names):
      continue
    try:
      record = json.loads(data)
    except ValueError:
      continue
    if (not isinstance(record, dict) or str(record.get("repo") or "").lower() not in repos
        or record.get("number") != number or record.get("type") not in (None, "pr")
        or path.name not in (f"{record.get('id')}.json", f"{record.get('id')}.record.json")):
      continue
    current = chosen.get(record["id"])
    if current is None or str(record.get("updated_at") or "") > str(current.get("updated_at") or ""):
      chosen[record["id"]] = record
  return list(chosen.values())


def ledger_review(record):
  """Contribute's pre-publication self-check of the staged candidate.

  Any agent run may record it (record_contribution_review in
  app/routes/github.py), so it is shown for context and never counts as the
  independent review a merge needs. Only a finished check carries a verdict.
  """
  review = record.get("quality_review")
  if not isinstance(review, dict) or not review.get("reviewed_head_sha"):
    return None
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  head, state = review["reviewed_head_sha"], review.get("state")
  return {"kind": "self_check", "source": f"Contribute self-check {record['id']}", "state": state,
          "verdict": state if state in ("all_clear", "changes_needed") else None, "counts": False,
          "head_sha": head, "base_sha": plan.get("base_sha") if plan.get("head_sha") == head else None,
          "at": review.get("reviewed_at"), "chat_id": review.get("chat_id")}


def review_runs(con, repos, number):
  """(run, target, outcome) for every review-run item naming this pull request, oldest run first."""
  found = []
  rows = con.execute(
    "SELECT id, mode, chat_id, created_at, options_json, targets_json, outcomes_json FROM contribution_review_runs "
    f"WHERE {' OR '.join(['targets_json LIKE ?'] * len(repos))} ORDER BY created_at, id",
    [f"%{repo}%" for repo in repos]).fetchall()
  for run_id, mode, chat_id, created_at, options, targets, outcomes in rows:
    outcomes = json.loads(outcomes or "{}")
    for target in json.loads(targets or "[]"):
      repo = str(target.get("repo", "")).lower()
      if repo in repos and target.get("number") == number:
        run = {"id": run_id, "mode": mode, "chat_id": chat_id, "created_at": created_at,
               "options": json.loads(options or "null") or {},
               "ended": (outcomes.get(RUN_STOP_KEY) or {}).get("state") == "requested"}
        found.append((run, target, outcomes.get(f"{repo}#{number}") or {}))
  return found


def is_private_review(entry):
  return isinstance(entry, dict) and entry.get("purpose") == PRIVATE_REVIEW


def accepted_receipt(item):
  """The independent all-clear receipt a review-run item accepted, or None.

  Mirrors `_all_clear_receipt` in app/routes/contribution_reviews.py (a test
  pins it): the item reported all clear for its head, naming a receipt that is
  not private, is still its reviewer's latest, is all clear and has passing tests.
  """
  receipts = [r for r in item.get("independent_reviews") or [] if isinstance(r, dict)]
  wanted = item.get("independent_receipt_id")
  receipt = next((r for r in receipts if wanted and r.get("id") == wanted and not is_private_review(r)), None)
  latest = next((r for r in reversed(receipts) if receipt and r.get("delegation_id") == receipt.get("delegation_id")), None)
  if (item.get("state") != "all_clear" or receipt is None or latest is not receipt
      or receipt.get("state") != "all_clear" or receipt.get("tests_passed") is not True
      or receipt.get("head_sha") != item.get("head_sha")):
    return None
  return receipt


def run_reviews(run, outcome):
  """Independent reviewers' receipts in one review-run item, in the order they reported.

  Review-only (private) receipts are never action evidence and are left out.
  `counts` marks the one receipt the run accepted as its all-clear.
  """
  accepted = accepted_receipt(outcome)
  return [{"kind": "independent", "source": f"review run {run['id']}", "state": receipt.get("state"),
           "verdict": receipt.get("state"), "counts": receipt is accepted,
           "head_sha": receipt["head_sha"], "base_sha": receipt.get("base_sha"),
           "at": run["created_at"], "chat_id": run["chat_id"]}
          for receipt in outcome.get("independent_reviews") or []
          if isinstance(receipt, dict) and receipt.get("head_sha") and not is_private_review(receipt)]


def merge_attempted(item):
  """Whether a review-run item (or one archived attempt) saved a merge attempt (contribution_review_runs)."""
  return item.get("merge_attempted") is True or item.get("state") in MERGE_ATTEMPT_STATES


def merge_settled(item):
  return any(item.get(field) for field in MERGE_SETTLEMENTS)


SETTLEMENT_WORDS = {"head_moved": "the head it was to merge moved", "pr_merged": "its pull request was merged",
                    "pr_closed_unmerged": "its pull request was closed without merging"}


def run_merge_attempts(runs):
  """Merge attempts review runs saved, current and archived, newest state per run and head.

  Any one of them for a head fences every guarded merge of that head
  (saved_merge_attempt); an unsettled one may still land.
  """
  found = {}
  for run, _, outcome in runs:
    history = outcome.get("merge_attempts") if isinstance(outcome.get("merge_attempts"), list) else []
    for attempt in [outcome, *history]:
      if isinstance(attempt, dict) and attempt.get("head_sha") and merge_attempted(attempt):
        found.setdefault((run["id"], attempt["head_sha"]), {
          "source": f"review run {run['id']}", "head_sha": attempt["head_sha"],
          "state": attempt.get("state") or "attempted", "armed_at": attempt.get("merge_armed_at"),
          "pending": not merge_settled(attempt) and not isinstance(attempt.get("queue_removal"), dict),
          "fences_head": True})
  return list(found.values())


def public_merge_blocker(mode, options, item):
  """What a review_merge grant that also publishes still needs before it may merge, or None.

  Mirrors `public_merge_blocker` in app/contribution_review_runs.py (a test pins it).
  """
  if mode != "review_merge" or options.get("post_review") is not True:
    return None
  if options.get("propose_verdict") is True and item.get("verdict_proposal"):
    proposal = item["verdict_proposal"]
    if proposal.get("event") != "APPROVE":
      return "the verdict sent was not an approval"
    if proposal.get("state") != "posted":
      return "the owner's approval is not posted on GitHub"
    if proposal.get("dismissed_on_github"):
      return "the owner's approval was dismissed on GitHub"
    return None
  if (item.get("public_review") or {}).get("state") != "posted":
    return "its review is not posted on GitHub"
  return None


def run_grant(run, target, outcome, live_head):
  """The approval a review run holds for this pull request, and the head it names."""
  if not isinstance(target.get("approval"), dict):
    return None
  head = target.get("head_sha")
  successor = outcome.get("successor")
  # Only review_fix_merge follows a receipted repair push to a successor head
  # (contribution_review_runs.effective_target); this reads the newest one.
  if run["mode"] == "review_fix_merge" and isinstance(successor, dict) and successor.get("head_sha"):
    head = successor["head_sha"]
  item_state = outcome.get("state") or "reviewing"
  # Only a review_merge run merges on its own all-clear. A takeover's repairs are
  # proposals the owner (or a chat approval) pushes, and the owner merges.
  covers_merge = run["mode"] in MERGING_MODES
  action = {"review": "private review only", "review_merge": "merge after the owner's Approve verdict",
            "review_fix_merge": TAKEOVER_ACTION}.get(run["mode"], run["mode"])
  waiting = public_merge_blocker(run["mode"], run["options"], outcome)
  settled = next((field for field in MERGE_SETTLEMENTS if outcome.get(field)), None)
  # A run merges only on its own accepted review of the head
  # (contribution_review_runs.require_independent_clear), never another run's.
  own_review = accepted_receipt(outcome)
  if run["ended"]:
    status = "granted, but the run was stopped or released"
  elif settled:
    status = f"granted, but {SETTLEMENT_WORDS[settled]} (item {item_state})"
  elif item_state == "merged":
    status = f"granted, but its pull request was merged (item {item_state})"
  elif waiting:
    status = f"granted, but {waiting} (item {item_state})"
  elif covers_merge and (own_review is None or own_review.get("head_sha") != head):
    status = (f"granted, but this run has not accepted its own independent all-clear of head {short(head)}, "
              f"so it cannot merge yet (item {item_state})")
  else:
    status = f"granted (item {item_state})"
  standing = status.startswith("granted (")
  return {"source": f"review run {run['id']}", "chat_id": run["chat_id"], "action": action,
          "covers_merge": covers_merge, "head_sha": head, "pins_reviewed_base": covers_merge, "status": status,
          "at": run["created_at"],
          "applies_to_live_head": None if live_head is None else (head == live_head and standing)}


def status_binding(action, body):
  canonical = json.dumps({"v": 1, "action": action, "body": body}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
  return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def match_status_binding(binding, repos, number, heads):
  """(action, head) whose exact chat-status request hashes to this binding, or None."""
  for head in heads:
    for repo in repos:
      for action in HASHABLE_ACTIONS:
        for method in (MERGE_METHODS if action == "merge" else ("absent",)):
          body = {"repo": repo, "number": number, "head_sha": head}
          if method != "absent":
            body["method"] = method
          if status_binding(action, body) == binding:
            return action, head
  return None


def approval_status(status, answer, outcome, answered_by, current):
  if status == "open":
    return "waiting for the owner", False
  if status == "withdrawn":
    return "withdrawn", False
  selected = (answer or {}).get("selected") if isinstance(answer, dict) else None
  if selected != ["0"]:
    return "declined", False
  if isinstance(outcome, dict) and outcome.get("status_effect") == "spent":
    return "approved, already used", False
  if answered_by not in OWNER_APPROVERS or not current:
    return "answered, but not a current answer by the owner", False
  return "approved", True


def claim_held(con, chat_id, spec):
  """Whether the chat still holds the exact claim its approval was asked under, as the apply route requires."""
  return con.execute(
    "SELECT 1 FROM agent_work_claims WHERE work_key = ? AND acquisition_id = ? AND owner_chat_id = ? "
    "AND released_at IS NULL AND completed_at IS NULL",
    (spec.get("work_key"), spec.get("acquisition"), chat_id)).fetchone() is not None


def approval_scope(item, live_head, state=None):
  """Why an approval can or cannot be acted on now, in words.

  Only an answered, unused approval for the live head applies. A request still
  waiting for the owner on that head is not about another version, so it must
  not read as one: that invites a second request for the same thing.
  """
  if state in ("merged", "closed"):
    return f"the pull request is {state}, so nothing here can be acted on"
  if item["applies_to_live_head"] is None:
    return "applies: unknown"
  if item["applies_to_live_head"]:
    return "applies to the live head"
  if live_head and item["head_sha"] == live_head:
    return "for the live head, but not an approval to act on now"
  if item["head_sha"] or item["status"] == "approved":
    return "for another version"
  return "not an approval to act on now"


def status_approvals(con, pr_id, repos, number, live_head, known_heads):
  approvals = []
  rows = con.execute(
    "SELECT id, chat_id, key, status, spec_json, answer_json, outcome_json, answered_by, "
    "answered_revision = revision, created_at FROM owner_input_requests "
    "WHERE key LIKE ? AND spec_json LIKE ? ORDER BY created_at, id", (STATUS_KEY_PREFIX + "%", f"%{pr_id}%")).fetchall()
  newest = {(chat_id, key): row_id for row_id, chat_id, key, *_ in rows}
  for row_id, chat_id, key, status, spec, answer, outcome, answered_by, current, created_at in rows:
    spec = json.loads(spec or "{}")
    if (spec.get("github_identity") or {}).get("pr_id") != pr_id:
      continue
    label, standing = approval_status(status, json.loads(answer or "null"), json.loads(outcome or "null"),
                                      answered_by, current)
    if standing and newest[chat_id, key] != row_id:
      label, standing = "approved, but a later request replaced it", False
    elif standing and not claim_held(con, chat_id, spec):
      label, standing = "approved, but its chat no longer holds the action", False
    prompt = str(spec.get("prompt") or "chat status action")
    # The platform writes the headline with the repository exactly as the request named it.
    named = re.search(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#" + str(number) + r"\b", prompt)
    candidates = list(dict.fromkeys([*repos, *([named.group(1)] if named else [])]))
    heads = list(dict.fromkeys(head for head in [live_head, *known_heads] if head))
    matched = match_status_binding(spec.get("platform_status"), candidates, number, heads)
    # The exact binding decides the action; the headline is only a fallback when nothing matched.
    is_merge = matched[0] == "merge" if matched else "merge" in prompt.lower()
    head = matched[1] if matched else None
    if matched:
      applies = standing and head == live_head
    elif is_merge:
      # A merge binding hashes only repository, number, head and method, and
      # every combination with the live head was tried: it names another head.
      applies = False
    else:
      applies = None if standing else False
    approvals.append({"source": f"chat approval {row_id}", "chat_id": chat_id, "action": prompt,
                      "covers_merge": is_merge, "head_sha": head, "status": label, "at": created_at,
                      "applies_to_live_head": None if live_head is None else applies})
  return approvals


def action_claim(con, chat_id, work_key):
  """'held', 'used' or 'gone': where the claim an approval was asked under stands for its chat.

  Completing the claim is how the acting chat reports the approved action done
  (finish_agent_work, which needs the owner's answer first); a released or
  transferred claim leaves the chat without the action.
  """
  row = con.execute("SELECT owner_chat_id, completed_at, released_at FROM agent_work_claims WHERE work_key = ?",
                    (work_key,)).fetchone()
  if row is None or row[0] != chat_id or row[2] is not None:
    return "gone"
  return "used" if row[1] is not None else "held"


def publication_approvals(con, record_ids, live_head):
  approvals = []
  for record_id in record_ids:
    rows = con.execute(
      "SELECT id, chat_id, status, spec_json, answer_json, outcome_json, answered_by, "
      "answered_revision = revision, created_at FROM owner_input_requests "
      "WHERE spec_json LIKE ? ORDER BY created_at, id", (f"%github:contribution:{record_id}:%",)).fetchall()
    keyed = [(row, str(json.loads(row[3] or "{}").get("work_key") or "")) for row in rows]
    newest = {(row[1], key): row[0] for row, key in keyed}
    for (row_id, chat_id, status, spec, answer, outcome, answered_by, current, created_at), key in keyed:
      match = CONTRIBUTION_APPROVAL_KEY.fullmatch(key)
      if not match or match.group(1) != record_id:
        continue
      label, standing = approval_status(status, json.loads(answer or "null"), json.loads(outcome or "null"),
                                        answered_by, current)
      if standing and newest[chat_id, key] != row_id:
        label, standing = "approved, but a later request replaced it", False
      elif standing:
        claim = action_claim(con, chat_id, key)
        if claim == "used":
          label, standing = "approved, already used", False
        elif claim == "gone":
          label, standing = "approved, but its chat no longer holds the action", False
      head = match.group(3)
      approvals.append({"source": f"publication approval {row_id}", "chat_id": chat_id,
                        "action": f"publish this version ({match.group(2)})", "covers_merge": False, "head_sha": head,
                        "status": label, "at": created_at,
                        "applies_to_live_head": None if live_head is None else (standing and head == live_head)})
  return approvals


def one_tap_key(repo, number, head):
  """The owner's one-tap merge work key (contribution_review_runs.merge_work_key; a test pins it)."""
  return f"github:{repo.lower()}:pr:{number}:{head}:merge"


def dispatch_window_open(armed_at, now):
  """Whether a write armed at ``armed_at`` may still land (dispatch_window_closed, inverted).

  An unreadable arm time stays open: the platform then counts from its own
  process start, which this script cannot see.
  """
  try:
    armed = datetime.fromisoformat(str(armed_at).replace("Z", "+00:00"))
  except ValueError:
    return True
  if armed.tzinfo is None:
    armed = armed.replace(tzinfo=timezone.utc)
  return now.timestamp() < armed.timestamp() + MERGE_DISPATCH_WINDOW_SECONDS


def merge_attempts(con, repos, number, now=None):
  now = now or datetime.now(timezone.utc)
  rows = [row for repo in repos for row in con.execute(
    "SELECT work_key, state, armed_at FROM contribution_direct_merge_attempts WHERE work_key LIKE ?",
    (one_tap_key(repo, number, "%"),))
    # LIKE reads "_" in a repository name as any character: keep only this pull request's exact key.
    if row[0] == one_tap_key(repo, number, row[0].split(":")[-2])]
  # The owner's one-tap merge: only an attempting or unknown one inside its
  # dispatch window may still land (unconfirmed_direct_merge); after it, a new one-tap frees it.
  return [{"source": "one-tap merge", "head_sha": key.split(":")[-2], "state": state, "armed_at": armed_at,
           "pending": state in ("attempting", "unknown") and dispatch_window_open(armed_at, now),
           "fences_head": False} for key, state, armed_at in rows]


def read_local(db_path, ledger_dir, repo, number, github):
  live_head = github["head"]["sha"] if github else None
  # A renamed repository answers to its old name; records may carry either.
  names = list(dict.fromkeys([repo, *([github["canonical_repo"].lower()] if github else [])]))
  con = connect_read_only(db_path)
  try:
    ledger = Path(ledger_dir) if ledger_dir else contribute_ledger(con)
    records = ledger_records(ledger, names, number)
    runs = review_runs(con, names, number)
    # Independent receipts keep run order, then the order each run admitted them:
    # receipts carry no time of their own, and only they count as the review.
    independent = [review for run, _, outcome in runs for review in run_reviews(run, outcome)]
    self_checks = sorted((review for review in (ledger_review(record) for record in records) if review),
                         key=lambda review: str(review.get("at") or ""))
    reviews = independent + self_checks
    grants = [grant for grant in (run_grant(run, target, outcome, live_head) for run, target, outcome in runs) if grant]
    known_heads = [review["head_sha"] for review in reviews] + [grant["head_sha"] for grant in grants]
    repos = list(dict.fromkeys([*names, *([github["canonical_repo"]] if github else [])]))
    approvals = grants
    if github:
      approvals += status_approvals(con, github["pr_id"], repos, number, live_head, known_heads)
    approvals += publication_approvals(con, [record["id"] for record in records], live_head)
    # Oldest first across every kind, so the newest are the ones shown.
    approvals.sort(key=lambda item: str(item.get("at") or ""))
    return {"independent": independent, "self_checks": self_checks, "reviews": reviews, "approvals": approvals,
            "merge_attempts": merge_attempts(con, names, number) + run_merge_attempts(runs),
            "contribute_records": sorted(record["id"] for record in records)}
  except (sqlite3.Error, ValueError, TypeError, AttributeError) as exc:
    raise ReadError("the Möbius review and approval records could not be read") from exc
  finally:
    con.close()


# ---------------------------------------------------------------- snapshot

def snapshot(repo, number, *, db=None, ledger_dir=None):
  repo = repo.lower()
  value = {"schema": 1, "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "repo": repo, "number": number, "read_failures": [], "unknown": []}
  github = None
  try:
    github = read_pull(repo, number)
  except ReadError as exc:
    value["read_failures"].append(f"GitHub: {exc}")
  if github:
    checks = group_checks(github.pop("check_nodes"), github.pop("check_total"), github.pop("required_contexts"))
    checks["rollup_state"] = github.pop("check_rollup")
    value.update({key: github[key] for key in (
      "title", "url", "state", "author", "viewer", "head", "base", "mergeable", "merge_state",
      "github_review_decision", "changes_requested_by", "merge_commit", "merged_at", "closed_at", "auto_merge", "merge_queue")})
    value["checks"] = checks
    value["behind_by"] = value["ahead_by"] = None
    if github["state"] in ("open", "draft"):
      if github["checks_commit"] not in (None, github["head"]["sha"]):
        value["unknown"].append("the checks GitHub returned belong to another commit")
      if not checks["complete"]:
        value["unknown"].append("more than 100 checks exist and not all were read")
      if not checks["required_list_readable"]:
        value["unknown"].append("the base branch's required-check list is not readable, so checks that never ran cannot be named")
      if github["changes_requested_by"] is None:
        value["unknown"].append("more than 100 writers reviewed and not every standing opinion was read")
      if github["mergeable"] not in ("MERGEABLE", "CONFLICTING"):
        value["unknown"].append("GitHub has not finished computing mergeability")
      try:
        compare = read_behind(repo, github["base"]["ref"], github["head"]["sha"])
        value["behind_by"], value["ahead_by"] = compare["behind_by"], compare["ahead_by"]
        value["base"]["sha"] = compare["base_sha"] or value["base"]["sha"]
      except ReadError as exc:
        value["read_failures"].append(f"GitHub compare: {exc}")
      if github["merge_state"] == "BEHIND" and not (github["base_is_default"] and github["default_has_queue"]):
        if github["base_is_default"]:
          value["behind_blocks"] = True
        else:
          value["unknown"].append("the head is behind its base and whether a merge queue serves that base is unknown")
  try:
    local = read_local(database_path(db), ledger_dir, repo, number, github)
  except ReadError as exc:
    value["read_failures"].append(f"Möbius records: {exc}")
    local = None
  live_head = github["head"]["sha"] if github else None
  if local:
    # Only an independent review-run receipt is the review: the newest of the
    # live head, else the newest of any head. A self-check is shown beside it.
    independent = local["independent"]
    latest = next((review for review in reversed(independent) if review["head_sha"] == live_head),
                  independent[-1] if independent else None)
    value["self_check"] = local["self_checks"][-1] if local["self_checks"] else None
    value["review"] = latest and {
      **latest, "matches_live_head": None if live_head is None else latest["head_sha"] == live_head,
      "base_moved_since": None if not (github and github["state"] in ("open", "draft")
                                       and latest["base_sha"] and value["base"]["sha"])
      else latest["base_sha"] != value["base"]["sha"]}
    value["reviews"] = local["reviews"]
    over = github is not None and github["state"] in ("merged", "closed")
    value["approvals"] = [{**item, "applies_to_live_head": False} if over else item for item in local["approvals"]]
    value["merge_attempts"] = local["merge_attempts"]
    value["contribute_records"] = local["contribute_records"]
  value["unknown"] = value["read_failures"] + value["unknown"]
  value["next_step"] = next_step(value)
  return value


def next_step(value):
  if value["unknown"]:
    return "Unknown: " + "; ".join(value["unknown"]) + ". Read again before any public step." + GUIDANCE
  state, head = value["state"], value["head"]["sha"]
  if state == "merged":
    merged_as = f" as {short(value['merge_commit'])}" if value.get("merge_commit") else ""
    return f"Nothing to do: merged{merged_as} from head {short(head)}." + GUIDANCE
  if state == "closed":
    return "Closed without merging; reopening it is the owner's decision." + GUIDANCE
  queue = value["merge_queue"]
  if queue["in_queue"]:
    where = f" at position {queue['position']}" if queue.get("position") else ""
    return f"In the merge queue{where}; let it run and do not enqueue or merge again." + GUIDANCE
  live_attempts = [attempt for attempt in value.get("merge_attempts") or [] if attempt["head_sha"] == head]
  for attempt in live_attempts:
    if attempt["pending"]:
      return (f"A merge of head {short(head)} was already sent ({attempt['source']}) and its result is "
              f"{attempt['state']}; observe it read-only and never send it again." + GUIDANCE)
  required, blockers = value["checks"]["required"], []
  rollup = value["checks"].get("rollup_state")
  fenced = [attempt for attempt in live_attempts if attempt["fences_head"]]
  if fenced:
    blockers.append(f"{fenced[-1]['source']} already attempted a merge of head {short(head)} "
                    f"({fenced[-1]['state']}) and no guarded route merges that head again, so only a repaired "
                    "successor head with a fresh independent review may merge")
  if state == "draft":
    blockers.append("it is a draft, and marking it ready needs approval")
  if required["failed"]:
    blockers.append("required checks failed: " + ", ".join(required["failed"])
                    + f" (scripts/ci-failures.sh {value['repo']} {value['number']})")
  elif rollup in ("FAILURE", "ERROR"):
    # merge_blocker refuses any failing check on the head, required or not.
    blockers.append("a check that is not required failed, and the guarded merge routes refuse a head with any "
                    f"failing check (scripts/ci-failures.sh {value['repo']} {value['number']})")
  if value["mergeable"] == "CONFLICTING":
    blockers.append("it conflicts with its base, so the branch needs an update")
  if (value["merge_state"] == "BLOCKED" and not required["failed"] and not required["running"]
      and not required["never_ran"]):
    blockers.append("GitHub reports merging blocked with the required checks passed (GitHub review decision "
                    f"{str(value['github_review_decision']).lower()}), so a required review or rule is unmet")
  if value.get("behind_blocks"):
    blockers.append(f"it is {value.get('behind_by')} commit(s) behind its base and no merge queue serves it, so the branch needs an update")
  review = value.get("review")
  if review is None:
    blockers.append(f"no independent review is recorded in this Möbius (a Contribute self-check does not count), "
                    f"so head {short(head)} needs one")
  elif not review["matches_live_head"]:
    blockers.append(f"the newest independent review covers {short(review['head_sha'])} but the head is now "
                    f"{short(head)}, so the live head needs a fresh review")
  elif review["verdict"] != "all_clear":
    blockers.append(f"the independent review of this head says {review['verdict']}, so address it and review again")
  elif not review["counts"]:
    blockers.append(f"{review['source']} has not accepted the independent all-clear of this head with passing "
                    "tests, so it is not yet evidence for a merge")
  merge_approvals = [item for item in value.get("approvals") or [] if item["covers_merge"]]
  applying = [item for item in merge_approvals if item["applies_to_live_head"]]
  moved = review is not None and review["base_moved_since"]
  if moved and applying and all(item.get("pins_reviewed_base") for item in applying):
    blockers.append("its base moved since the review, and the review run that may merge it needs a fresh review of the new base")
  changes = value.get("changes_requested_by") or []
  run_only = bool(applying) and all(item["source"].startswith("review run ") for item in applying)
  if changes and run_only:
    # The review run's merge asks the PR machine's not_ready_to_merge, which refuses any standing change request.
    blockers.append(f"{', '.join(changes)} asked for changes and has not approved since, so the review run's "
                    "merge is refused while that request stands")
  waiting = required["running"] + required["never_ran"]
  if not waiting and rollup in ("PENDING", "EXPECTED"):
    waiting = ["checks that are not required"]
  if blockers:
    pending = f"; checks are also still pending ({', '.join(waiting)})" if waiting else ""
    return "Blocked: " + "; ".join(blockers) + pending + "." + GUIDANCE
  asked = [item for item in merge_approvals
           if item["status"] == "waiting for the owner" and item["head_sha"] == head]
  own = bool(value.get("author")) and value.get("author") == value.get("viewer")
  takeovers = [item for item in value.get("approvals") or []
               if item["source"].startswith("review run ") and not item["covers_merge"]
               and item["action"] == TAKEOVER_ACTION and item["head_sha"] == head]
  if applying:
    approval = (f"then the guarded merge route may merge head {short(head)}: "
                f"{applying[-1]['source']} covers this head, and only its own chat "
                f"({str(applying[-1]['chat_id'])[:8]}) can use it")
    if run_only:
      approval += ", while no other agent's job holds the pull request"
  elif asked:
    approval = (f"then merging head {short(head)} waits on {asked[-1]['source']}, already open for the owner "
                "in that chat, so do not ask again")
  elif not own:
    approval = (f"then merging head {short(head)} needs the owner's approval card: none recorded here applies "
                "to it, and a cited message covers only the connected account's own pull request")
  elif not waiting and rollup != "SUCCESS":
    approval = (f"then merging head {short(head)} needs the owner's approval card: none recorded here applies "
                "to it, and a cited message needs every check on the head passed (none registered is not enough)")
  else:
    approval = (f"then merging head {short(head)} needs the owner's approval: none recorded here applies to it, "
                "so once every check on the head passed, cite a message the owner typed in the acting chat "
                "that covers it, or ask")
  if takeovers and not applying:
    approval += (f"; {takeovers[-1]['source']} is a takeover, which never merges: its all-clear only readies "
                 "the owner's own Merge")
  if changes and not run_only:
    approval += f"; {', '.join(changes)} asked for changes and has not approved since"
  if moved:
    approval += ("; its base moved since the review, so a merge that needs a review of the exact base "
                 "(a review run, or a cited message for a pull request in one) needs a fresh one")
  if waiting:
    return "Wait for checks (" + ", ".join(waiting) + "); " + approval + "." + GUIDANCE
  return ("Ready: no check is failing or pending and the live head has an accepted independent all-clear review; "
          + approval + "." + GUIDANCE)


def render(value):
  lines = [f"{value['repo']}#{value['number']} · {value.get('state', 'state unknown')} · as of {value['as_of']}"]
  if value.get("title"):
    lines.append(f"  {value['title']}")
  if "head" in value:
    who = f" by {value['author']}" if value.get("author") else ""
    you = " (you)" if value.get("author") and value.get("author") == value.get("viewer") else ""
    behind = ("" if value.get("behind_by") is None
              else f" · {value['behind_by']} behind, {value['ahead_by']} ahead")
    lines.append(f"Head     {short(value['head']['sha'])}{who}{you} · base {value['base']['ref']} "
                 f"{short(value['base']['sha'])}{behind}")
    lines.append(f"Merge    GitHub says {str(value['mergeable']).lower()} · state {str(value['merge_state']).lower()}"
                 f" · GitHub review decision {str(value['github_review_decision']).lower()}"
                 + (f" · changes requested by {', '.join(value['changes_requested_by'])}"
                    if value.get("changes_requested_by") else "")
                 + f" · auto-merge {'on' if value['auto_merge'] else 'off'}")
    checks = value["checks"]
    required = checks["required"]
    parts = []
    for group in GROUPS:
      names = required[group]
      if group == "never_ran" and not checks["required_list_readable"]:
        parts.append("never ran unknown")
        continue
      parts.append(f"{len(names)} {group.replace('_', ' ')}" + (f" ({', '.join(names)})" if names and group != "passed" else ""))
    other = checks["other"]
    lines.append("Checks   required: " + " · ".join(parts))
    lines.append("         others: " + ", ".join(f"{other[group]} {group}" for group in other if other[group]) if any(other.values()) else "         others: none")
    queue = value["merge_queue"]
    if queue["in_queue"]:
      queue_text = f"queued at position {queue['position']} ({str(queue['state']).lower()}) since {queue['enqueued_at']}"
    else:
      queue_text = "not queued"
    if queue["last_removal"]:
      queue_text += f"; last removal {queue['last_removal']['at']}: {queue['last_removal']['reason']}"
    lines.append(f"Queue    {queue_text}")
  if "review" in value:
    review = value["review"]
    if review is None:
      lines.append("Review   no independent review recorded in this Möbius")
    else:
      matches = {True: "matches the live head", False: "does NOT match the live head", None: "live head unknown"}
      accepted = "" if review["verdict"] != "all_clear" or review["counts"] else " (not accepted by its run)"
      lines.append(f"Review   independent {review['verdict']}{accepted} at {short(review['head_sha'])} against base "
                   f"{short(review['base_sha'])} ({review['source']}, run started {str(review['at'])[:16]}) · "
                   f"{matches[review['matches_live_head']]}" + (" · base moved since" if review.get("base_moved_since") else ""))
    check = value.get("self_check")
    if check:
      outcome = check["verdict"] or f"{check['state']} (in progress, no verdict yet)"
      lines.append(f"Self     Contribute self-check {outcome} at {short(check['head_sha'])} ({str(check['at'])[:16]}); "
                   "shown for context, never counts as the review")
    approvals = value["approvals"]
    lines.append("Approvals" + ("" if approvals else "  none recorded in this Möbius"))
    live = (value.get("head") or {}).get("sha")
    # The newest eight, plus any older one that still applies to the live head.
    shown = [item for index, item in enumerate(approvals)
             if index >= len(approvals) - 8 or item["applies_to_live_head"]]
    for item in shown:
      lines.append(f"  - {item['status']} · {item['action']} · head {short(item['head_sha'])} · "
                   f"{approval_scope(item, live, value.get('state'))} · {item['source']} (chat {str(item['chat_id'])[:8]})")
    if len(approvals) > len(shown):
      lines.append(f"  ({len(approvals) - len(shown)} older approvals in --json)")
    for attempt in value.get("merge_attempts") or []:
      lines.append(f"Merge attempt at head {short(attempt['head_sha'])}: {attempt['state']} ({attempt['source']}, "
                   f"armed {attempt['armed_at']}{', may still land' if attempt['pending'] else ''})")
  lines.append("Next step: " + value["next_step"])
  return "\n".join(lines)


def main():
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("--json", action="store_true", help="print the snapshot as JSON")
  parser.add_argument("--db", help=argparse.SUPPRESS)
  parser.add_argument("--ledger-dir", help=argparse.SUPPRESS)
  parser.add_argument("repo", help="owner/repo")
  parser.add_argument("pr", help="pull-request number")
  args = parser.parse_args()
  if not REPO.fullmatch(args.repo) or not args.pr.isdecimal() or int(args.pr) <= 0:
    parser.error("expected owner/repo and a positive pull-request number")
  value = snapshot(args.repo, int(args.pr), db=args.db, ledger_dir=args.ledger_dir)
  print(json.dumps(value, indent=2, sort_keys=True) if args.json else render(value))
  return 2 if value["read_failures"] else 0


if __name__ == "__main__":
  sys.exit(main())
