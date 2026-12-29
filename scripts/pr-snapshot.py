#!/usr/bin/env python3
"""Read-only decision snapshot of one GitHub pull request.

Prints, dated, what an agent needs before any public step on a pull request:
its state, head and base, how far it is behind its base branch, mergeability,
whether the connected account may merge there, writers' change requests still standing,
required checks grouped by outcome, merge-queue position or last removal, the
newest independent review this Möbius recorded and whether it still covers the
live head (a Contribute self-check is shown but never counts as that review),
merge attempts already saved for the head, the approvals recorded here for the
pull request (review-run grants, chat status and repair cards, approval cards
keyed to it, Contribute publication approvals) and whether each still applies to
the live head, the agent jobs (review runs, Respond chats) that hold the pull
request, whether a message the owner typed may be cited for a merge in each chat
that owns a review run of it, and one guidance line naming what may happen next
or what blocks it. A review_merge run merges on its own all-clear on the base it
pinned, as the platform's review route does; a takeover never merges.

The next-step line is guidance only: it grants no approval, and when a read
failed or a fact is indeterminate it says unknown instead of guessing. The
guarded routes re-check everything themselves before any public action.

The platform's rules for these answers live inside the running server, so
this script mirrors the ones it needs: each mirror names its source, and a
test pins it against the platform. A change to one of those rules must update
its mirror here, and facts only the running server knows (whether a chat still
has a next move) read as "may". A read-only platform route answering from the
real functions is the intended replacement for these mirrors.

Reads: one GraphQL query for the pull request (plus one small compare query
while it is open), the Möbius database opened read-only in one read
transaction, and the Contribute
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
# The platform's data root (Settings.data_dir, from DATA_DIR), where app records live.
DEFAULT_DATA_DIR = "/data"
GUIDANCE = " This line is guidance and grants no approval."
# The independent review Möbius agents ask for before a merge (the contributing and github-workflows skills)
# is their own review rule on any repository, not a platform refusal.
POLICY = "Möbius agents' review policy, not a platform refusal"

QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  viewer { login databaseId }
  repository(owner: $owner, name: $name) {
    nameWithOwner viewerPermission isArchived isDisabled
    pullRequest(number: $number) {
      id number title url state isDraft author { login }
      headRefName headRefOid baseRefName
      mergeable mergeStateStatus reviewDecision isMergeQueueEnabled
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
# A required check that has not reported is pending, as the platform reads
# GitHub's rollup (contribution_pr_facts.ROLLUP_CHECKS: PENDING and EXPECTED).
GROUPS = ("passed", "failed", "running", "skipped", "not_reported")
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
# The run modes that merge on their own all-clear (report_outcome's
# `body.state == "all_clear" and row.mode == "review_merge"` branch, which needs
# no independent receipt). A takeover (review_fix_merge) never merges: its
# accepted all-clear only readies the owner's own Merge. A private review never
# merges. Tests drive the platform's report route for each mode and pin it.
MERGING_MODES = ("review_merge",)
TAKEOVER_ACTION = "propose repairs; the owner merges"
# Chat status approvals: the request key prefix the platform saves them under
# (ask_chat_status_approval in app/routes/contribution_reviews.py).
STATUS_KEY_PREFIX = "pr-status-"
# Chat status actions whose card pins a review run instead of the pull request
# (repair_identity and scope_identity: a run id, never a pr_id).
RUN_ACTIONS = ("repair-push", "repair-scope")
# A pull request named in an ordinary approval's work key
# (owner_input_requests._KEY_PULL_RE; a test pins it).
KEY_PULL = re.compile(r"(?:^|:)github:([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+):pr:(\d+)(?=:|$)")
# Every kind of approval read for a pull request, as the text names them.
APPROVAL_KINDS = ("review-run grants", "chat status cards", "repair-push and repair-scope cards",
                  "approval cards whose work key names this pull request", "Contribute publication approvals")
# Merge states the guarded merge routes accept (merge_blocker in
# app/contribution_review_runs.py; a test pins it): CLEAN, plus BEHIND when a
# merge queue serves the pull request.
MERGE_STATES = ("CLEAN",)
MERGE_STATES_WITH_QUEUE = ("CLEAN", "BEHIND")
# Repair receipts that are audited non-effects, never part of a takeover's
# successor chain (contribution_review_runs.REPAIR_NON_EFFECTS).
REPAIR_NON_EFFECTS = ("rejected", "discarded", "superseded")
# The one-job-per-PR lookup (_pr_job and _job_on_pull in
# app/routes/contribution_reviews.py): item and run states as the run view reads them.
SETTLED_ITEMS = ("all_clear", "merged", "queued")
OWNER_ITEMS = ("needs_you", "merge_unknown", "ready_unknown", "ready_unattributable", "verdict_pending",
               "verdict_unknown")
SENDING_ITEMS = ("merging", "pushing", "marking_ready", "verdict_posting")
HALTED_RUNS = ("stopped", "failed", "interrupted")
# Chat turn states that are still running (models.NONTERMINAL_RUN_STATUSES).
NONTERMINAL_RUN_STATUSES = ("running", "parked", "resume_pending")
FIRST_TURN_GRACE_SECONDS = 120
# Saved item words that mean the review reported, so its lifecycle has left the
# states a chat's end or the clock can stall (contribution_review_lifecycle.RESULT_EVENTS).
RESULT_WORDS = ("all_clear", "merging", "merge_unknown", "queued", "merged", "needs_you", "repairing", "pushing",
                "push_unknown")
# A Contribute "Respond to feedback" chat's scope (_RESPOND_SCOPE): the chat itself is the job.
RESPOND_SCOPE = re.compile(r"contribute-address:(.+)#([0-9]+)")
JOB_BUSY = "An agent is already working on this PR."
# Chat status actions a cited owner message approves only under the server's
# own conditions (CITED_CONDITIONED in app/routes/contribution_reviews.py).
CITED_CONDITIONED = ("merge", "ready")
# Who answered an approval with a quoted chat message (owner_input_requests.OWNER_MESSAGE_ANSWER).
OWNER_MESSAGE_ANSWER = "owner_message"
# GitHub's viewerPermission as the REST repository permissions merge_permission reads
# (contribution_review_runs.merge_permission: push, maintain or admin, on a repository
# that is neither archived nor disabled); a test pins it against that function.
PERMISSION_FLAGS = {"ADMIN": ("admin", "maintain", "push"), "MAINTAIN": ("maintain", "push"), "WRITE": ("push",),
                    "TRIAGE": (), "READ": ()}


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


def opinion_standing(reviews, author, head):
  """Writers' standing opinions on GitHub, as the review run's merge reads them.

  Mirrors the PR machine (contribution_pr_machine.derive on
  contribution_pr_facts.opinions, as not_ready_to_merge uses it; a test pins it):
  each writer's latest opinionated review, bots and the author left out.
  `changes` asks for changes at any commit (an older request still stands);
  `approved_at_head` approved this exact head; `approved_older` approved only an
  older commit, which the platform counts only when it finds the same change at
  the head (a read this script does not make).
  """
  def names(test):
    found = {}
    for login, state, commit in people:
      if test(state, commit):
        found[login.lower()] = login
    return list(found.values())

  people = []
  for node in reviews:
    if not isinstance(node, dict) or not node.get("state"):
      continue
    user = node.get("author") or {}
    login = user.get("login") or "ghost"
    if user.get("__typename") == "Bot" or login.lower() == str(author or "").lower():
      continue
    people.append((login, node["state"], (node.get("commit") or {}).get("oid")))
  at_head = names(lambda state, commit: state == "APPROVED" and commit == head)
  return {"changes": (names(lambda state, commit: state == "CHANGES_REQUESTED" and commit == head)
                      + names(lambda state, commit: state == "CHANGES_REQUESTED" and commit != head)),
          "approved_at_head": at_head,
          "approved_older": names(lambda state, commit: state == "APPROVED" and commit != head)}


def merge_permission(permission, archived, disabled):
  """Whether the connected account may merge here, as merge_permission reads it; None when GitHub did not say."""
  if permission not in PERMISSION_FLAGS or not isinstance(archived, bool) or not isinstance(disabled, bool):
    return None
  return not (archived or disabled) and bool(PERMISSION_FLAGS[permission])


def merge_gate(mergeable, merge_state, queue_enabled, review_decision, rollup, may_merge=True):
  """Which of GitHub's merge facts the guarded merge routes refuse, or None when all pass.

  Mirrors merge_blocker in app/contribution_review_runs.py after its open and
  head checks (a test pins it): 'permission' when the connected account may not
  merge (merge_permission), 'queue' when the merge-queue policy is unknown,
  'state' for mergeability or a merge state outside the allowlist, 'review' for
  GitHub's review decision, 'checks' for the head's check rollup (None when no
  check registered).
  """
  if may_merge is not True:
    return "permission"
  if not isinstance(queue_enabled, bool):
    return "queue"
  if mergeable != "MERGEABLE" or merge_state not in (MERGE_STATES_WITH_QUEUE if queue_enabled else MERGE_STATES):
    return "state"
  if review_decision not in (None, "APPROVED"):
    return "review"
  if rollup is not None and rollup != "SUCCESS":
    return "checks"
  return None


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
    # None when more writers reviewed than were read.
    standing = (opinion_standing(opinions["nodes"] or [], author, head)
                if opinions["totalCount"] <= len(opinions["nodes"] or []) else None)
    facts = {
      "canonical_repo": repository["nameWithOwner"],
      "may_merge": merge_permission(repository["viewerPermission"], repository["isArchived"],
                                    repository["isDisabled"]),
      "viewer": (data.get("viewer") or {}).get("login"),
      "viewer_id": (data.get("viewer") or {}).get("databaseId"),
      "pr_id": pull["id"], "title": pull["title"], "url": pull["url"], "state": state,
      "author": author,
      "head": {"sha": head, "ref": pull["headRefName"]},
      "checks_commit": commit.get("oid"),
      "base": {"ref": pull["baseRefName"], "sha": ((pull["baseRef"] or {}).get("target") or {}).get("oid")},
      "mergeable": pull["mergeable"], "merge_state": pull["mergeStateStatus"],
      # As pull_checks reads it for merge_blocker; None when GitHub did not say.
      "merge_queue_enabled": pull["isMergeQueueEnabled"] if isinstance(pull["isMergeQueueEnabled"], bool) else None,
      "github_review_decision": pull["reviewDecision"],
      "changes_requested_by": standing and standing["changes"],
      "approved_at_head_by": standing and standing["approved_at_head"],
      "approved_older_by": standing and standing["approved_older"],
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
  other = {group: 0 for group in GROUPS if group != "not_reported"}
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
    required["not_reported"] = {name for name in required_contexts if (name, True) not in best}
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
  """The Möbius database, read-only, inside one read transaction.

  Every read below then sees the same moment, even while the platform writes
  (a WAL snapshot is taken at the first read and kept until the connection closes).
  """
  if not path.is_file():
    raise ReadError("the Möbius database is not readable here")
  con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10, isolation_level=None)
  try:
    con.execute("BEGIN")
  except sqlite3.Error:
    con.close()
    raise
  return con


def records_dir(app_id):
  """One app's contribution records folder (contribution_records.records_dir; a test pins it)."""
  data_dir = os.environ.get("DATA_DIR") or os.environ.get("data_dir") or DEFAULT_DATA_DIR
  return Path(data_dir) / "apps" / str(app_id) / "contributions"


def contribute_ledger(con):
  row = con.execute("SELECT id FROM apps WHERE slug = 'contribute' AND deleted_at IS NULL ORDER BY id LIMIT 1").fetchone()
  return records_dir(row[0]) if row else None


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
  """(run, target, item) for every review-run item naming this pull request, oldest run first."""
  found = []
  rows = con.execute(
    "SELECT id, mode, chat_id, created_at, options_json, targets_json, outcomes_json, app_id, github_actor_id "
    f"FROM contribution_review_runs WHERE {' OR '.join(['targets_json LIKE ?'] * len(repos))} ORDER BY created_at, id",
    [f"%{repo}%" for repo in repos]).fetchall()
  for run_id, mode, chat_id, created_at, options, targets, outcomes, app_id, actor_id in rows:
    outcomes = json.loads(outcomes or "{}")
    targets = json.loads(targets or "[]")
    for target in targets:
      repo = str(target.get("repo", "")).lower()
      if repo in repos and target.get("number") == number:
        run = {"id": run_id, "mode": mode, "chat_id": chat_id, "created_at": created_at, "app_id": app_id,
               "github_actor_id": actor_id, "options": json.loads(options or "null") or {},
               "targets": targets, "outcomes": outcomes,
               "ended": (outcomes.get(RUN_STOP_KEY) or {}).get("state") == "requested"}
        found.append((run, target, outcomes.get(f"{repo}#{number}") or {}))
  return found


class ChainError(Exception):
  """A takeover's successor head the platform refuses (409); the message is safe for display."""


def receipted_target(head, base, item):
  """(head, base) after a takeover's confirmed repair pushes (contribution_review_runs._receipted_target).

  A saved successor counts only at the end of an unbroken chain of pushed repair
  receipts from the selected head, on the last receipt's base; anything else is
  refused, as the platform refuses it.
  """
  successor = item.get("successor")
  if successor is None:
    return head, base
  if not isinstance(successor, dict):
    raise ChainError("its saved successor head is unreadable")
  current, confirmed = head, None
  for receipt in item.get("repair_attempts") or []:
    if receipt.get("state") in REPAIR_NON_EFFECTS:
      continue
    if receipt.get("state") != "pushed":
      break
    if receipt.get("from_sha") != current:
      raise ChainError("its repair receipt chain is ambiguous")
    current, confirmed = receipt.get("head_sha"), receipt
  if successor.get("head_sha") != current or confirmed is None or successor.get("base_sha") != confirmed.get("base_sha"):
    raise ChainError("its successor head has no confirmed guarded repair receipt")
  return successor["head_sha"], successor["base_sha"]


def effective_target(mode, target, item):
  """(head, base) the run may act on now (contribution_review_runs.effective_target; a test pins it).

  Only a takeover moves: to a receipted repair push's successor, and to a base
  advance the server observed for that same head. Every other mode keeps the
  head and base it was selected at. Raises ChainError where the platform refuses.
  """
  head, base = target.get("head_sha"), target.get("base_sha")
  if mode != "review_fix_merge":
    return head, base
  head, base = receipted_target(head, base, item)
  advance = item.get("base_advance")
  if isinstance(advance, dict) and advance.get("head_sha") == head and advance.get("from_base_sha") == base:
    base = advance["base_sha"]
  return head, base


def approved_merge_waiting(mode, item):
  """contribution_review_runs.approved_merge_waiting: a posted approval whose granted merge never ran."""
  proposal = item.get("verdict_proposal") or {}
  return (mode == "review_merge" and item.get("state") == "all_clear" and proposal.get("state") == "posted"
          and proposal.get("event") == "APPROVE" and not proposal.get("dismissed_on_github")
          and not merge_attempted(item))


def verdict_overlay(mode, item):
  """contribution_review_runs.verdict_overlay: the item state a verdict proposal adds."""
  state = (item.get("verdict_proposal") or {}).get("state")
  if state in ("proposed", "posting", "unknown"):
    return {"proposed": "verdict_pending", "posting": "verdict_posting", "unknown": "verdict_unknown"}[state]
  if approved_merge_waiting(mode, item):
    return "needs_you"
  if state == "not_dispatched" or (state == "discarded" and mode == "review_merge" and not merge_attempted(item)):
    return "needs_you"
  return None


def projected_state(mode, item):
  """One item's state as the run view shows it (the `projected` step of contribution_review_runs.view)."""
  outcome = {"state": "reviewing", **item}
  attempt = outcome.get("ready_attempt") or {}
  ready = {"unknown": "ready_unknown", "unattributable": "ready_unattributable", "attempting": "marking_ready"}
  if attempt.get("state") in ready:
    return ready[attempt["state"]]
  return verdict_overlay(mode, outcome) or outcome["state"]


def private_review_pending(mode, target, item):
  """Whether a private reviewer of a review-only revision has not reported (private_review_pending)."""
  revision = item.get("review_only_revision")
  if not isinstance(revision, dict):
    return False
  try:
    if revision.get("head_sha") == effective_target(mode, target, item)[0]:
      return False
  except ChainError:
    return False
  head, base = revision.get("head_sha"), revision.get("base_sha")
  steps = [step for step in item.get("reviewer_steps") or [] if is_private_review(step)
           and step.get("head_sha") == head and step.get("base_sha") == base]
  return bool(steps) and not any(
    receipt.get("delegation_id") == steps[-1].get("delegation_id") and receipt.get("head_sha") == head
    and receipt.get("base_sha") == base for receipt in item.get("independent_reviews") or [])


def run_view_state(run):
  """The whole run's state word as contribution_review_runs.view computes it."""
  outcomes = run["outcomes"]
  keys = [f"{str(t.get('repo', '')).lower()}#{t.get('number')}" for t in run["targets"]]
  states = [projected_state(run["mode"], outcomes.get(key) or {}) for key in keys]
  state = ("needs_you" if any(s in {"needs_you", "merge_unknown", "ready_unknown", "ready_unattributable",
                                     "verdict_pending", "verdict_posting", "verdict_unknown"} for s in states)
           else "complete" if all(s in {"all_clear", "merged"} for s in states)
           else "queued" if all(s in {"queued", "merged", "all_clear"} for s in states)
           else "marking_ready" if "marking_ready" in states else "pushing" if "pushing" in states
           else "repairing" if "repairing" in states else "reviewing")
  if any(((outcomes.get(key) or {}).get("public_review") or {}).get("state") in {"posting", "unknown", "not_dispatched"}
         for key in keys):
    state = "needs_you"
  for target, key in zip(run["targets"], keys):
    try:
      effective_target(run["mode"], target, outcomes.get(key) or {})
    except ChainError:
      state = "needs_you"  # one ambiguous receipt chain needs the owner
  return state


def parse_time(value):
  """A database or ISO time as an aware UTC datetime, or None."""
  try:
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
  except ValueError:
    return None
  return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def chat_facts(con, chat_id):
  """(exists, pending question, last turn status, any turn) for one chat, as the run view reads them."""
  chat = con.execute("SELECT pending_question_id FROM chats WHERE id = ?", (chat_id,)).fetchone()
  last = con.execute("SELECT status FROM chat_runs WHERE chat_id = ? ORDER BY started_at DESC LIMIT 1",
                     (chat_id,)).fetchone()
  return chat is not None, bool(chat and chat[0]), last[0] if last else None, last is not None


def agent_settings(raw):
  """A chat's agent settings as coerce_agent_settings reads them: a dict, or a legacy JSON string holding one."""
  value = raw
  for _ in range(2):  # the column's own JSON, then a legacy string inside it
    if isinstance(value, str):
      try:
        value = json.loads(value)
      except ValueError:
        return {}
  return dict(value) if isinstance(value, dict) else {}


def frozen_model_matches(frozen, chat):
  """_frozen_model_matches in app/routes/contribution_reviews.py (a test pins it).

  `chat` is the owning chat's (provider, agent_settings_json) row, or None when it is gone.
  """
  if not isinstance(frozen, dict) or not frozen.get("model"):
    return True
  actual = agent_settings(chat[1]) if chat else {}
  return bool(chat and chat[0] == frozen.get("provider") and actual.get("model") == frozen["model"]
              and actual.get("effort") == frozen.get("reasoning_effort"))


def frozen_mismatch(con, run):
  """Whether the run's owning chat no longer matches its frozen model choice (the run view's needs_you)."""
  chat = con.execute("SELECT provider, agent_settings_json FROM chats WHERE id = ?", (run["chat_id"],)).fetchone()
  return not frozen_model_matches(run["options"], chat)


def one_run_job(run, target, item, facts, now, moves, stall, frozen_mismatch):
  """The job state one run holds on this PR for one answer to what the database cannot say, or None.

  Follows _run_view, _conversation_overlay, _job_on_pull and _run_job in
  app/routes/contribution_reviews.py. `moves` is whether anything will still move
  its chat (the chat handoff projection), `stall` whether the review lifecycle's
  hour of silence has stalled it, `frozen_mismatch` whether the chat's model no
  longer matches the run's frozen choice (read from the database: frozen_mismatch).
  """
  exists, asking, last, any_turn = facts
  state = projected_state(run["mode"], item)
  pending = private_review_pending(run["mode"], target, item)
  private = ("reviewing" if exists and moves else "stalled") if pending else None
  if state in SETTLED_ITEMS and private is None:
    return None
  view_state = run_view_state(run)
  if view_state != "complete" and frozen_mismatch:
    view_state = "needs_you"
  complete = view_state == "complete"
  if not complete and asking:
    execution = "awaiting_owner"
  elif not complete and last in HALTED_RUNS:
    execution = last
  elif view_state == "reviewing" and last == "completed" and not moves:
    execution = "interrupted"
  elif not complete and stall:
    execution = "interrupted"
  else:
    execution = last
  if not complete and run["ended"]:
    execution = "stopped"
  if execution == "awaiting_owner":
    job = "needs_answer"
  elif execution in HALTED_RUNS:
    job = "stalled"
  elif private == "reviewing":
    job = "running"
  elif state in SETTLED_ITEMS + OWNER_ITEMS + SENDING_ITEMS:
    job = "stalled" if private == "stalled" else None
  else:
    job = "running"
  created = parse_time(run["created_at"])
  never_started = not any_turn and created is not None and (now - created).total_seconds() > FIRST_TURN_GRACE_SECONDS
  if job and (run["ended"] or (job == "running" and never_started)):
    job = "stalled"
  return job


def review_live(item):
  """Whether the item's review lifecycle is still one a chat's end can stall; None when a saved vector decides.

  Without a saved vector the platform seeds one reviewing and moves it by the
  item's word (contribution_review_lifecycle.review_vector): a reported word
  leaves the live states.
  """
  if item.get("lifecycle") is not None:
    return None
  return item.get("state", "reviewing") not in RESULT_WORDS


def run_job(con, run, target, item, now):
  """The job one review run holds on this PR: {"state", "certain"}, or None when it certainly holds nothing.

  Whether its chat still has a next move (the chat handoff: a turn running in
  the platform's own process, a helper, a Wait, a parked turn, a Goal) and the
  lifecycle's hour of silence are known only to the running platform. The
  database settles them when the chat has an open question (it moves) or is
  gone (it does not, and its review stalls); otherwise every answer is tried,
  and a run that holds the PR under some of them and not others reads as
  possibly holding it.
  """
  facts = chat_facts(con, run["chat_id"])
  exists, asking, last, _ = facts
  if not exists:
    moves_options = (False,)
  elif asking:
    moves_options = (True,)
  else:
    moves_options = (True, False)
  created = parse_time(run["created_at"])
  live = review_live(item)
  mismatch = frozen_mismatch(con, run)
  outcomes = set()
  for moves in moves_options:
    # _chat_standing: a turn still running works without asking; a finished one works while something moves it.
    working = last in NONTERMINAL_RUN_STATUSES or (last == "completed" and moves)
    ended = (not exists or last in HALTED_RUNS
             or (last is None and created is not None and (now - created).total_seconds() > FIRST_TURN_GRACE_SECONDS))
    if working or asking:
      stalls = (False,)
    elif ended and live is not None:
      stalls = (live,)  # a chat that is over stalls a live review at once
    else:
      stalls = (False, True)  # the hour of silence, or a saved vector
    for stall in stalls:
      outcomes.add(one_run_job(run, target, item, facts, now, moves, stall, mismatch))
  holding = {job for job in outcomes if job not in (None, "stalled")}
  if not holding:
    return None
  if len(outcomes) == 1:
    return {"state": holding.pop(), "certain": True}
  return {"state": "/".join(sorted(holding)), "certain": False}


def respond_pull(settings):
  """The (lowercased repo, number) a Respond chat's scope names (_respond_pull), or None."""
  scope = agent_settings(settings).get("chat_scope")
  found = RESPOND_SCOPE.fullmatch(scope.strip()) if isinstance(scope, str) else None
  return (found[1].lower(), int(found[2])) if found else None


def respond_jobs(con, repos, number):
  """Contribute Respond chats on this pull request (_respond_chats with any app), each with the app that started it.

  Which routes count them is job_blockers' part.

  Such a chat holds its pull request while its chat handoff says something
  still moves it. An open question says so; whether a turn runs in the
  platform's process or a quiet chat still has a helper, a Wait, a parked turn
  or a Goal is known only to the running platform, so it reads as possibly
  holding the pull request.
  """
  rows = con.execute(
    "SELECT id, agent_settings_json, created_by_app_id FROM chats WHERE deleted_at IS NULL AND created_by_app_id IS NOT NULL "
    "AND CAST(agent_settings_json AS TEXT) LIKE '%contribute-address:%' ORDER BY created_at, id").fetchall()
  wanted = {(repo.lower(), number) for repo in repos}
  jobs = []
  for chat_id, settings, app_id in rows:
    if respond_pull(settings) not in wanted:
      continue
    _, asking, last, _ = chat_facts(con, chat_id)
    jobs.append({"kind": "respond", "source": f"Respond chat {chat_id}", "chat_id": chat_id, "run_id": None,
                 "app_id": app_id,
                 "state": "needs_answer" if asking else "running", "certain": asking,
                 "turn_running": last in NONTERMINAL_RUN_STATUSES, "held_by": f"Chat {chat_id} holds it."})
  return jobs


def run_endpoint(run):
  """run_endpoint in app/contribution_review_runs.py (a test pins it): where a run's own routes live."""
  prefix = f"/api/github/contributions/{run['app_id']}" if run["app_id"] is not None else "/api/github"
  return f"{prefix}/review-runs/{run['id']}"


def pr_jobs(con, runs, repos, number, now):
  """Every agent job that holds, or may hold, this pull request: review runs first, then Respond chats."""
  jobs = []
  for run, target, item in runs:
    job = run_job(con, run, target, item, now)
    if job:
      jobs.append({"kind": "review_run", "source": f"review run {run['id']}", "chat_id": run["chat_id"],
                   "run_id": run["id"], **job,
                   "held_by": (f"Review run {run['id']} in chat {run['chat_id']} holds it. If that run can no "
                               f"longer continue, ask its chat to release it (POST {run_endpoint(run)}/release).")})
  return jobs + respond_jobs(con, repos, number)


def cited_message_rules(runs, live_head, live_base, viewer_id):
  """For each chat that owns a review run of this PR: may a message cited there approve a merge or ready?

  Mirrors _run_evidence and _check_cited_facts in app/routes/contribution_reviews.py
  (a test drives apply_chat_status_approval against it): the chat's newest run
  naming the PR, whatever its mode or state, decides. Its effective head must be
  the live head and its item must hold an accepted independent all-clear
  (_all_clear_receipt) on that head and its base; the live base must still be
  that receipt's base and the connected account the run's. Only a takeover
  saves an accepted receipt, so the chat of a private review or review_merge run
  can never cite one. A chat that owns no run of the PR asks no receipt.
  """
  newest = {}
  for run, target, item in runs:
    current = newest.get(run["chat_id"])
    if current is None or str(run["created_at"]) >= str(current[0]["created_at"]):
      newest[run["chat_id"]] = (run, target, item)
  rules = []
  for chat_id, (run, target, item) in newest.items():
    why = None
    try:
      head, base = effective_target(run["mode"], target, item)
    except ChainError as exc:
      head, base, why = None, None, str(exc)
    receipt = accepted_receipt(item) if why is None else None
    if why is not None:
      rules.append({"chat_id": chat_id, "run_id": run["id"], "run_mode": run["mode"], "may_cite": False, "why": why})
      continue
    if live_head is None or head != live_head:
      why = f"its run's head {short(head)} is not the live head"
    elif receipt is None or item.get("head_sha") != head or receipt.get("base_sha") != base:
      why = ("it saves no accepted all-clear receipt (a private review or review_merge run never does)"
             if run["mode"] != "review_fix_merge" else "its takeover holds no accepted all-clear of this head and base")
    elif live_base is None:
      why = "the live base is unknown"
    elif receipt.get("base_sha") != live_base:
      why = f"the base moved since its accepted all-clear (on {short(receipt.get('base_sha'))})"
    elif viewer_id is None:
      why = "the connected GitHub account could not be read"
    elif str(run["github_actor_id"]) != str(viewer_id):
      why = "the connected GitHub account is not the one its run names"
    rules.append({"chat_id": chat_id, "run_id": run["id"], "run_mode": run["mode"], "may_cite": why is None,
                  "why": why})
  return rules


# cited_card_refusal's words when a merge card's only refusal is the head's checks.
CITED_CHECKS_REFUSAL = ("the platform refuses it when applied until every check on the head has passed (none "
                        "registered is not enough)")


def cited_card_refusal(approval, value):
  """(why, certain) the platform refuses a merge or ready card answered by a quoted owner message, or None.

  Applying such a card re-checks the quoted message's own conditions before it
  spends the approval (apply_chat_status_approval through _cited_conditions, and
  _cited_merge_guard on the merge's own read): the connected account authored the
  pull request; for a merge every check on the head passed; and when the card's
  chat owns a review run of the pull request, that chat's cited-message rule
  (cited_message_rules) holds. A card the owner tapped is not re-checked.
  """
  if not (approval.get("answered_by_message") and approval.get("applies_to_live_head")
          and approval.get("status_action") in CITED_CONDITIONED):
    return None
  rule = next((rule for rule in value.get("cited_message") or [] if rule["chat_id"] == approval["chat_id"]), None)
  if rule is not None and not rule["may_cite"]:
    return f"the platform refuses it when applied: {rule['why']}", True
  if not value.get("viewer") or not value.get("author"):
    return "whether the connected GitHub account authored the pull request could not be read", False
  if value["viewer"].lower() != value["author"].lower():
    return ("the platform refuses it when applied: the connected GitHub account did not author this pull request, "
            "and a quoted message approves only its own"), True
  if approval["status_action"] == "merge" and not value.get("checks_green"):
    return CITED_CHECKS_REFUSAL, True
  return None


def is_private_review(entry):
  return isinstance(entry, dict) and entry.get("purpose") == PRIVATE_REVIEW


def accepted_receipt(item):
  """The independent all-clear receipt a review-run item accepted, or None.

  Mirrors `_all_clear_receipt` in app/routes/contribution_reviews.py (a test
  pins it): the item reported all clear for its head, naming a receipt that is
  not private, is still its reviewer's latest, is all clear and has passing tests.
  Only a takeover's all-clear saves the receipt it was accepted on
  (require_independent_clear); review and review_merge results name none.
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


def quoted(text, limit=120):
  """Text flattened to one bounded line and JSON-quoted, or "" when there is none."""
  line = " ".join("".join(ch if ch >= " " else " " for ch in str(text or "")).split())
  if not line:
    return ""
  line = line if len(line) <= limit else line[:limit - 1] + "…"
  return json.dumps(line, ensure_ascii=False)


def untrusted(text, limit=120, what="its saved summary"):
  """Text someone outside the platform wrote, labelled and quoted as untrusted data, or "" when there is none.

  A run's summary is written after reading pull-request content, a pull
  request's title by its author, and an ordinary approval card's prompt and
  option labels by the agent that asked, so none is instructions: the platform
  quotes such text as untrusted data (the re-review brief in
  contribution_review_runs fences it). One line cannot hold a fence, so it is
  flattened to one line, bounded, and JSON-quoted as contribution_choices quotes
  data: no text inside can close the quote, and a label always precedes it.
  """
  text = quoted(text, limit)
  return f"{what}, quoted as untrusted data: {text}" if text else ""


def receipt_counts(mode, item, receipt, receipts):
  """Whether one independent receipt is the run's all-clear of its head.

  A takeover saves the receipt it accepted (accepted_receipt). A private review
  and a review_merge run save none (report_outcome), so there the receipt counts
  when it is its reviewer's latest, all clear with passing tests, and the run's
  own result for that head is all clear too.
  """
  if mode == "review_fix_merge":
    return receipt is accepted_receipt(item)
  latest = next((r for r in reversed(receipts) if r.get("delegation_id") == receipt.get("delegation_id")), None)
  return (latest is receipt and receipt.get("state") == "all_clear" and receipt.get("tests_passed") is True
          and item.get("state") == "all_clear" and item.get("head_sha") == receipt.get("head_sha"))


def run_reviews(run, item):
  """Independent reviewers' receipts in one review-run item, in the order they reported.

  Review-only (private) receipts are never action evidence and are left out.
  Each carries its run's own result for the same head, which is what a
  private review or review_merge run reports in place of accepting a receipt.
  """
  receipts = [r for r in item.get("independent_reviews") or [] if isinstance(r, dict)]
  return [{"kind": "independent", "source": f"review run {run['id']}", "run_mode": run["mode"],
           "state": receipt.get("state"), "verdict": receipt.get("state"),
           "counts": receipt_counts(run["mode"], item, receipt, receipts),
           "run_item_state": item.get("state") if item.get("head_sha") == receipt["head_sha"] else None,
           "run_item_summary": untrusted(item.get("summary")) if item.get("head_sha") == receipt["head_sha"] else "",
           "head_sha": receipt["head_sha"], "base_sha": receipt.get("base_sha"),
           "delegation_id": receipt.get("delegation_id"), "at": run["created_at"], "chat_id": run["chat_id"]}
          for receipt in receipts if receipt.get("head_sha") and not is_private_review(receipt)]


def reviewer_starts(con, ids):
  """When each reviewer delegation started (delegations.created_at), by id; unknown ids are left out."""
  wanted = sorted({value for value in ids if isinstance(value, str) and value})
  if not wanted:
    return {}
  rows = con.execute(f"SELECT id, created_at FROM delegations WHERE id IN ({', '.join('?' * len(wanted))})",
                     wanted).fetchall()
  return {row[0]: str(row[1]) for row in rows if row[1]}


def run_results(runs):
  """Each run's own reported result per head, oldest first: shown beside the independent reviews, never counted as one.

  A run without separate reviewers (the default review prompt asks for none) reports only its own verdict.
  It is the run's own judgement, not an independent review: it is merge evidence only for that
  review_merge run's own merge.
  """
  found = []
  for run, _, item in runs:
    state = item.get("state")
    if item.get("head_sha") and state and state != "reviewing":
      found.append({"kind": "run_own", "source": f"review run {run['id']}", "run_mode": run["mode"],
                    "state": state,
                    "head_sha": item["head_sha"], "summary": untrusted(item.get("summary")),
                    "verdict": verdict_of(item), "at": run["created_at"], "chat_id": run["chat_id"]})
  return found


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
    if proposal.get("state") == "proposed":
      return "its proposed approval waits for the owner to submit it in Contribute"
    if proposal.get("state") != "posted":
      return "the owner's approval is not posted on GitHub"
    if proposal.get("dismissed_on_github"):
      return "the owner's approval was dismissed on GitHub"
    return None
  if (item.get("public_review") or {}).get("state") != "posted":
    return "its review is not posted on GitHub"
  return None


def run_action(mode, options, item):
  """What a run was granted, by its mode and publishing options (PUBLISHING_MODES: review and review_merge publish when asked)."""
  if mode == "review_fix_merge":
    return TAKEOVER_ACTION
  steps = []
  if options.get("post_review") is True:
    steps.append("propose a verdict for the owner to submit" if options.get("propose_verdict") is True
                 else "post its review on GitHub")
  if (item.get("public_review") or {}).get("state") == "posted":
    steps.append("review posted")
  if mode == "review_merge":
    return "merge on its own all-clear" + (f" ({'; '.join(steps)})" if steps else "")
  return "review" + (f" ({'; '.join(steps)})" if steps else " (private review only)")


def verdict_of(item):
  """A proposed verdict's event and state, or None (verdict_overlay names its state for the owner)."""
  proposal = item.get("verdict_proposal")
  if not isinstance(proposal, dict):
    return None
  return {"event": proposal.get("event"), "state": proposal.get("state"),
          "waits_for_owner": proposal.get("state") == "proposed"}


def run_grant(run, target, item, live_head):
  """What one review run's grant allows on this pull request now, and why not when it cannot.

  Every run is the owner's consent: approved in its chat (the target carries
  `approval`) or selected by the owner in Contribute (_admit_run), and both
  grant alike. Only a review_merge run merges, on its own all-clear
  (report_outcome): no independent receipt is needed, but its item must be all
  clear for its selected head with no merge saved yet and its public step
  confirmed (public_merge_blocker). The base it pinned must still be the live
  one too (assert_current_base): next_step compares that with the live base.
  """
  try:
    head, base = effective_target(run["mode"], target, item)
    chain = None
  except ChainError as exc:
    head, base, chain = None, None, str(exc)
  state = item.get("state") or "reviewing"
  covers_merge = run["mode"] in MERGING_MODES
  action = run_action(run["mode"], run["options"], item)
  settled = next((field for field in MERGE_SETTLEMENTS if item.get(field)), None)
  waiting = resend = None
  resumable = False
  # A merge the gate refused is saved as needs_you with the refusal as its summary, but
  # the grant continues on the evidence it froze when its public step was sent
  # (_merge_continues): the run's chat reports its all-clear again and the live gates decide.
  evidence_state = (item.get("frozen_evidence") or item).get("state")
  if run["ended"]:
    blocker = "the run was stopped or released"
  elif chain:
    blocker = chain + ", so the platform refuses it until the owner clarifies"
  elif settled:
    blocker = SETTLEMENT_WORDS[settled]
  elif state == "merged":
    blocker = "its pull request was merged"
  elif covers_merge and merge_attempted(item):
    blocker = f"it already sent its merge of head {short(item.get('head_sha'))}"
  elif covers_merge and (item.get("head_sha") != head or state == "reviewing"):
    blocker = f"it has not reported its own review of head {short(head)}"
  elif covers_merge and evidence_state != "all_clear":
    # No frozen all-clear: its own last result stands until its chat reports again.
    summary = untrusted(item.get("summary"))
    blocker = (f"its last result for head {short(head)} is saved as {state}" + (f" ({summary})" if summary else "")
               + ", and its own chat can report again once that has cleared")
    resumable = True
  else:
    blocker = public_merge_blocker(run["mode"], run["options"], item)
    if covers_merge and blocker is None and state != "all_clear":
      summary = untrusted(item.get("summary"))
      resend = "its earlier merge was refused" + (f" ({summary})" if summary else "")
    # Only a proposal still waiting for the owner's own submit clears without anything new from an agent.
    if blocker and (item.get("verdict_proposal") or {}).get("state") == "proposed":
      waiting = blocker
  return {"kind": "review_run", "source": f"review run {run['id']}", "chat_id": run["chat_id"], "app_id": run["app_id"],
          "granted_by": ("the owner's approval in its chat" if isinstance(target.get("approval"), dict)
                         else "the owner's selection in Contribute"),
          "action": action, "covers_merge": covers_merge, "head_sha": head, "base_sha": base,
          "base_ref": target.get("base_ref"),
          "blocker": blocker, "waiting": waiting, "resend": resend, "resumable": resumable,
          "verdict": verdict_of(item),
          "status": f"granted, but {blocker} (item {state})" if blocker else f"granted (item {state})",
          "at": run["created_at"],
          "applies_to_live_head": None if live_head is None else (head == live_head and blocker is None)}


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


def match_run_binding(binding, identity, item, repos, number):
  """(action, head) of a repair card a review run's identity pins.

  A repair-push card names one proposed attempt (repair_identity), and its exact
  request is the pull request's head that attempt repairs: when that hashes to
  the binding, the head is known. A repair-scope card's request holds the files
  and reason asked for, which are not kept here, so its head stays unknown.
  """
  push, scope = RUN_ACTIONS
  attempt_id = identity.get("attempt_id")
  if not attempt_id:
    return scope, None
  attempt = next((a for a in item.get("repair_attempts") or []
                  if isinstance(a, dict) and a.get("id") == attempt_id), None)
  for repo in repos:
    body = {"repo": repo, "number": number, "head_sha": (attempt or {}).get("from_sha"),
            "run_id": identity.get("run_id"), "attempt_id": attempt_id}
    if attempt and status_binding(push, body) == binding:
      return push, attempt["from_sha"]
  return push, None


def approval_status(status, answer, outcome, answered_by, current):
  """An approval's standing as apply_chat_status_approval reads it (a test drives that route against it)."""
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


def named_repos(prompt, number):
  """Repositories a platform headline names with this number, spelled as it wrote them."""
  return re.findall(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#" + str(number) + r"\b", prompt)


def status_approvals(con, pr_id, repos, number, live_head, known_heads, runs):
  """Chat status cards for this pull request (ask_chat_status_approval).

  A card whose identity pins the pull request's node id is matched by it. A
  repair-push or repair-scope card pins only its review run (repair_identity,
  scope_identity), and one run can hold several pull requests, so it is matched
  by a run already loaded for this pull request together with the repository
  and number its headline names.
  """
  run_items = {run["id"]: item for run, _, item in runs}
  needles = ([pr_id] if pr_id else []) + list(run_items)
  if not needles:
    return []
  rows = con.execute(
    "SELECT id, chat_id, key, status, spec_json, answer_json, outcome_json, answered_by, "
    "answered_revision = revision, created_at FROM owner_input_requests "
    f"WHERE key LIKE ? AND ({' OR '.join(['spec_json LIKE ?'] * len(needles))}) ORDER BY created_at, id",
    (STATUS_KEY_PREFIX + "%", *(f"%{needle}%" for needle in needles))).fetchall()
  newest = {(chat_id, key): row_id for row_id, chat_id, key, *_ in rows}
  wanted = {repo.lower() for repo in repos}
  heads = list(dict.fromkeys(head for head in [live_head, *known_heads] if head))
  approvals = []
  for row_id, chat_id, key, status, spec, answer, outcome, answered_by, current, created_at in rows:
    spec = json.loads(spec or "{}")
    identity = spec.get("github_identity") or {}
    prompt = str(spec.get("prompt") or "chat status action")
    named = named_repos(prompt, number)
    candidates = list(dict.fromkeys([*repos, *named]))
    if pr_id and identity.get("pr_id") == pr_id:
      matched = match_status_binding(spec.get("platform_status"), candidates, number, heads)
      # The exact binding decides the action; the headline is only a fallback when nothing matched.
      is_merge = matched[0] == "merge" if matched else "merge" in prompt.lower()
    elif identity.get("run_id") in run_items and any(name.lower() in wanted for name in named):
      matched = match_run_binding(spec.get("platform_status"), identity, run_items[identity["run_id"]],
                                  candidates, number)
      is_merge = False
    else:
      continue
    label, standing = approval_status(status, json.loads(answer or "null"), json.loads(outcome or "null"),
                                      answered_by, current)
    if standing and newest[chat_id, key] != row_id:
      label, standing = "approved, but a later request replaced it", False
    elif standing and not claim_held(con, chat_id, spec):
      label, standing = "approved, but its chat no longer holds the action", False
    head = matched[1] if matched else None
    if head:
      applies = standing and head == live_head
    elif is_merge:
      # A merge binding hashes only repository, number, head and method, and
      # every combination with the live head was tried: it names another head.
      applies = False
    else:
      applies = None if standing else False
    approvals.append({"kind": "status_card", "source": f"chat approval {row_id}", "chat_id": chat_id,
                      "action": prompt, "status_action": matched[0] if matched else None,
                      "covers_merge": is_merge, "head_sha": head, "status": label, "at": created_at,
                      "answered_by_message": answered_by == OWNER_MESSAGE_ANSWER,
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


def claimed_status(con, chat_id, key, label, standing, replaced):
  """An answered approval's label once a later request or its work claim is taken into account."""
  if standing and replaced:
    return "approved, but a later request replaced it" if label == "approved" else label + ", but a later request replaced it", False
  if standing:
    claim = action_claim(con, chat_id, key)
    if claim == "used":
      return ("approved, already used" if label == "approved" else label + ", and its action was since reported done"), False
    if claim == "gone":
      return ("approved, but its chat no longer holds the action" if label == "approved"
              else label + ", but its chat no longer holds the action"), False
  return label, standing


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
      label, standing = claimed_status(con, chat_id, key, label, standing, newest[chat_id, key] != row_id)
      head = match.group(3)
      approvals.append({"kind": "publication", "source": f"publication approval {row_id}", "chat_id": chat_id,
                        "action": f"publish this version ({match.group(2)})", "covers_merge": False, "head_sha": head,
                        "status": label, "at": created_at,
                        "applies_to_live_head": None if live_head is None else (standing and head == live_head)})
  return approvals


def chosen_option(status, answer, spec, answered_by, current):
  """An ordinary approval card's answer in words: its options are the asking agent's own,
  so which one means yes is not knowable here (owner_input_requests reports only the option chosen)."""
  if status == "open":
    return "waiting for the owner", False
  if status == "withdrawn":
    return "withdrawn", False
  if answered_by not in OWNER_APPROVERS or not current:
    return "answered, but not a current answer by the owner", False
  selected = (answer or {}).get("selected") if isinstance(answer, dict) else None
  if not selected:
    return "answered without an option chosen", False
  # Stored as one choice field whose options carry ids (owner_input_requests._approval_spec).
  options = ((spec.get("fields") or [{}])[0] or {}).get("options") or []
  labels = {str(option.get("id")): option.get("label") for option in options if isinstance(option, dict)}
  chosen = ", ".join(f"option {index}" + (f" ({untrusted(labels[str(index)], 60, 'the label the asking agent wrote')})"
                                         if quoted(labels.get(str(index))) else "") for index in selected)
  return f"the owner chose {chosen}", True


def key_head(key, heads):
  """The head an ordinary work key names: a full commit, or a prefix of exactly one known head."""
  segments = key.split(":")
  full = next((segment for segment in segments if OID.fullmatch(segment)), None)
  if full:
    return full
  for segment in segments:
    if re.fullmatch(r"[0-9a-f]{7,39}", segment):
      found = [head for head in heads if head.startswith(segment)]
      if len(found) == 1:
        return found[0]
  return None


def work_key_approvals(con, repos, number, live_head, known_heads):
  """Ordinary approval cards whose work key names this pull request.

  The key form is github:<owner>/<repo>:pr:<number>:…, as the owner_input
  tool describes it and request_links reads it (KEY_PULL). No guarded route
  spends such a card, so it never covers a merge, and whether it applies stays
  the acting agent's judgment: it reads as the option the owner chose.
  """
  rows = con.execute(
    "SELECT id, chat_id, status, spec_json, answer_json, answered_by, answered_revision = revision, created_at "
    "FROM owner_input_requests WHERE key NOT LIKE ? AND spec_json LIKE ? ORDER BY created_at, id",
    (STATUS_KEY_PREFIX + "%", f"%:pr:{number}%")).fetchall()
  wanted = {repo.lower() for repo in repos}
  heads = list(dict.fromkeys(head for head in [live_head, *known_heads] if head))
  keyed = []
  for row in rows:
    spec = json.loads(row[3] or "{}")
    key = str(spec.get("work_key") or "")
    if spec.get("kind") == "approval" and any(repo.lower() in wanted and int(found) == number
                                              for repo, found in KEY_PULL.findall(key)):
      keyed.append((row, spec, key))
  newest = {(row[1], key): row[0] for row, _, key in keyed}
  approvals = []
  for (row_id, chat_id, status, _, answer, answered_by, current, created_at), spec, key in keyed:
    label, standing = chosen_option(status, json.loads(answer or "null"), spec, answered_by, current)
    label, standing = claimed_status(con, chat_id, key, label, standing, newest[chat_id, key] != row_id)
    head = key_head(key, heads)
    action = key.split(":")[-1]
    approvals.append({"kind": "work_key_card", "source": f"approval card {row_id}", "chat_id": chat_id,
                      "action": (untrusted(spec.get("prompt"), 120, "its asking agent's prompt")
                                 or untrusted(key, 120, "its work key")), "covers_merge": False,
                      "status_action": action if action in CITED_CONDITIONED else None,
                      "head_sha": head, "status": label, "at": created_at,
                      "applies_to_live_head": (None if live_head is None or (standing and head in (None, live_head))
                                               else False)})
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


def read_local(db_path, ledger_dir, repo, number, github, now=None):
  now = now or datetime.now(timezone.utc)
  live_head = github["head"]["sha"] if github else None
  # A renamed repository answers to its old name; records may carry either.
  names = list(dict.fromkeys([repo, *([github["canonical_repo"].lower()] if github else [])]))
  con = None
  try:
    con = connect_read_only(db_path)
    ledger = Path(ledger_dir) if ledger_dir else contribute_ledger(con)
    records = ledger_records(ledger, names, number)
    runs = review_runs(con, names, number)
    # Receipts carry no time of their own, and only they count as the review. A reviewer started later
    # reviewed later, so they are ordered by when each reviewer started, keeping run order and then the
    # order each run admitted them where that is unknown (a run starts before its reviewers).
    independent = [review for run, _, item in runs for review in run_reviews(run, item)]
    started = reviewer_starts(con, [review["delegation_id"] for review in independent])
    independent.sort(key=lambda review: started.get(review["delegation_id"]) or str(review["at"] or ""))
    self_checks = sorted((review for review in (ledger_review(record) for record in records) if review),
                         key=lambda review: str(review.get("at") or ""))
    reviews = independent + self_checks
    grants = [run_grant(run, target, item, live_head) for run, target, item in runs]
    known_heads = [review["head_sha"] for review in reviews] + [grant["head_sha"] for grant in grants]
    repos = list(dict.fromkeys([*names, *([github["canonical_repo"]] if github else [])]))
    pr_id = github["pr_id"] if github else None
    approvals = (grants + status_approvals(con, pr_id, repos, number, live_head, known_heads, runs)
                 + work_key_approvals(con, repos, number, live_head, known_heads)
                 + publication_approvals(con, [record["id"] for record in records], live_head))
    # Oldest first across every kind, so the newest are the ones shown.
    approvals.sort(key=lambda item: str(item.get("at") or ""))
    # Without the pull request's node id, only its repair cards are matched.
    checked = [kind for kind in APPROVAL_KINDS if pr_id or kind != "chat status cards"]
    return {"independent": independent, "self_checks": self_checks, "reviews": reviews, "approvals": approvals,
            "approval_kinds_checked": checked,
            "merge_attempts": merge_attempts(con, names, number, now) + run_merge_attempts(runs),
            "jobs": pr_jobs(con, runs, repos, number, now), "runs": runs, "run_results": run_results(runs),
            "contribute_records": sorted(record["id"] for record in records)}
  # Only the reads this reports: the database, the ledger files and their JSON.
  # A programming error is not an unreadable record and is raised as it is.
  except (sqlite3.Error, OSError, json.JSONDecodeError) as exc:
    raise ReadError("the Möbius review and approval records could not be read") from exc
  finally:
    if con is not None:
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
      "title", "url", "state", "author", "viewer", "head", "base", "mergeable", "merge_state", "merge_queue_enabled",
      "github_review_decision", "changes_requested_by", "approved_at_head_by", "approved_older_by",
      "merge_commit", "merged_at", "closed_at", "auto_merge", "merge_queue", "may_merge")})
    value["checks"] = checks
    value["behind_by"] = value["ahead_by"] = None
    if github["state"] in ("open", "draft"):
      if github["checks_commit"] not in (None, github["head"]["sha"]):
        value["unknown"].append("the checks GitHub returned belong to another commit")
      if not checks["complete"]:
        value["unknown"].append("more than 100 checks exist and not all were read")
      if not checks["required_list_readable"]:
        value["unknown"].append("the base branch's required-check list is not readable, so required checks that have not reported yet cannot be named")
      if github["changes_requested_by"] is None:
        value["unknown"].append("more than 100 writers reviewed and not every standing opinion was read")
      if github["mergeable"] not in ("MERGEABLE", "CONFLICTING") or github["merge_state"] == "UNKNOWN":
        value["unknown"].append("GitHub has not finished computing mergeability")
      if github["merge_queue_enabled"] is None:
        value["unknown"].append("GitHub did not say whether a merge queue serves this pull request")
      if github["may_merge"] is None:
        value["unknown"].append("GitHub did not say whether the connected account may merge in this repository")
      value["merge_gate"] = merge_gate(github["mergeable"], github["merge_state"], github["merge_queue_enabled"],
                                       github["github_review_decision"], checks["rollup_state"], github["may_merge"])
      value["checks_green"] = github["checks_commit"] == github["head"]["sha"] and checks["rollup_state"] == "SUCCESS"
      try:
        compare = read_behind(repo, github["base"]["ref"], github["head"]["sha"])
        value["behind_by"], value["ahead_by"] = compare["behind_by"], compare["ahead_by"]
        value["base"]["sha"] = compare["base_sha"] or value["base"]["sha"]
      except ReadError as exc:
        value["read_failures"].append(f"GitHub compare: {exc}")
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
    results = local["run_results"]
    value["run_result"] = next((result for result in reversed(results) if result["head_sha"] == live_head),
                               results[-1] if results else None)
    over = github is not None and github["state"] in ("merged", "closed")
    value["approvals"] = [{**item, "applies_to_live_head": False} if over else item for item in local["approvals"]]
    value["approval_kinds_checked"] = local["approval_kinds_checked"]
    value["merge_attempts"] = local["merge_attempts"]
    value["contribute_records"] = local["contribute_records"]
    value["jobs"] = [] if over else local["jobs"]
    value["cited_message"] = [] if over else cited_message_rules(
      local["runs"], live_head, (value.get("base") or {}).get("sha"), github["viewer_id"] if github else None)
    for approval in value["approvals"]:
      refusal = cited_card_refusal(approval, value)
      if refusal:
        why, certain = refusal
        approval.update(status=f"approved by a quoted owner message, but {why}", cited_refusal=why,
                        cited_waits_for_checks=why == CITED_CHECKS_REFUSAL,
                        applies_to_live_head=False if certain else None)
  value["unknown"] = value["read_failures"] + value["unknown"]
  value["next_step"] = next_step(value)
  return value


def standing_words(items, head, what):
  """How an action on the live head stands: an approval applies, one waits for the owner, or an ordinary card
  was answered (its chat judges what the chosen option approves); None when none of these.

  An ordinary card keyed github:<repo>:pr:<n>[:<head>]:<action> names its action at the end of its work key;
  one whose key names no head is about this pull request at any head.
  """
  def for_head(item):
    return item["head_sha"] == head or (item.get("kind") == "work_key_card" and item["head_sha"] is None)
  applying = [item for item in items if item["applies_to_live_head"]]
  asked = [item for item in items if item["status"] == "waiting for the owner" and for_head(item)]
  answered = [item for item in items if item.get("kind") == "work_key_card" and item["applies_to_live_head"] is None
              and for_head(item)]
  if applying:
    return (f"{applying[-1]['source']} approves {what} head {short(head)}, and only its own chat "
            f"({str(applying[-1]['chat_id'])[:8]}) can use it")
  if asked:
    return f"{what} head {short(head)} waits on {asked[-1]['source']}, already open for the owner in that chat, so do not ask again"
  if answered:
    card = answered[-1]
    return (f"{card['source']} in chat {str(card['chat_id'])[:8]} has the owner's answer ({card['status']}); whether "
            f"that approves {what} head {short(head)} is that chat's judgement, and the guarded route still needs "
            "its own approval card or a cited message")
  return None


def cited_refusals(approvals, head, action):
  """Cards for this head answered by a quoted owner message that the platform refuses when applied, in words."""
  refused = [item for item in approvals if item.get("cited_refusal") and item.get("status_action") == action
             and item["head_sha"] == head]
  return (f"{refused[-1]['source']} was approved by a quoted owner message, and {refused[-1]['cited_refusal']}"
          if refused else None)


def gate_blockers(value, waiting):
  """Why the guarded merge routes refuse this head, in words, driven by merge_gate alone (empty when it passes).

  merge_gate names the first of GitHub's facts merge_blocker refuses; the words
  only explain it from the facts behind it. Checks still pending are said by the
  caller (wait for them), and failing checks are named here when they are why.
  """
  gate = value.get("merge_gate")
  if gate is None:
    return []
  required, rollup = value["checks"]["required"], value["checks"].get("rollup_state")
  decision, merge_state = value["github_review_decision"], value["merge_state"]
  queue = value.get("merge_queue_enabled") is True
  words = []
  if gate == "permission":
    return ["the connected GitHub account may not merge in this repository (it needs write, maintain or admin, on a "
            "repository that is neither archived nor disabled), so the guarded merge routes refuse it"]
  if required["failed"]:
    words.append("required checks failed: " + ", ".join(required["failed"])
                 + f" (scripts/ci-failures.sh {value['repo']} {value['number']})")
  elif rollup in ("FAILURE", "ERROR"):
    words.append("a check that is not required failed, and the guarded merge routes refuse a head with any "
                 f"failing check (scripts/ci-failures.sh {value['repo']} {value['number']})")
  checks_explain = bool(words or waiting)
  decision_words = (f"GitHub's review decision is {str(decision).lower()}, and the guarded merge routes need it "
                    "approved or not required")
  if gate == "queue":
    words.append("GitHub did not say whether a merge queue serves it, and the guarded merge routes refuse then")
  elif gate == "state":
    if value["mergeable"] == "CONFLICTING":
      words.append("it conflicts with its base, so the branch needs an update")
    elif value["mergeable"] != "MERGEABLE":
      words.append(f"GitHub reports it {str(value['mergeable']).lower()}, and the guarded merge routes need it mergeable")
    elif merge_state == "DRAFT" and value["state"] == "draft":
      pass  # the draft blocker says it
    elif merge_state == "BEHIND":
      words.append(f"it is {value.get('behind_by')} commit(s) behind its base and no merge queue serves it, "
                   "so the branch needs an update")
    elif merge_state in ("BLOCKED", "UNSTABLE") and checks_explain:
      pass  # the failing or pending checks explain it
    elif merge_state == "BLOCKED" and decision not in (None, "APPROVED"):
      words.append(decision_words)
    elif merge_state == "BLOCKED":
      words.append("GitHub reports merging blocked with the required checks passed (GitHub review decision "
                   f"{str(decision).lower()}), so a required review or rule is unmet")
    else:
      words.append(f"GitHub reports merge state {str(merge_state).lower()}, and the guarded merge routes accept only "
                   + ("clean or behind (a merge queue serves it)" if queue else "clean"))
  elif gate == "review":
    words.append(decision_words)
  elif gate == "checks" and not checks_explain:
    words.append(f"GitHub reports the head's checks as {str(rollup).lower()}, and the guarded merge routes need "
                 "every check passed")
  return words


def job_blockers(jobs, run_route=None):
  """The agent jobs that hold, or may hold, this pull request, in words: (blockers, caveats).

  Every merge route and status change asks whether another agent job holds the
  pull request (pr_machine.job_busy), but not every route counts the same jobs.
  A review run counts on every route (_pr_job), except on its own merge
  (exclude_run_id). A Respond chat counts on a chat-approved merge or status
  change (_chat_status_job: any app's Respond chats) and on the routes of the
  app that started it (_pr_job's _respond_job with that app id); a review run's
  own merge passes its run's app id, so a core run (no app) counts none.
  `run_route` is the review-run grant whose own merge is the route, or None.

  A review run whose review has not finished and whose chat may still move, or
  a Respond chat whose turn is still saved as running, reads as holding it
  unless that chat has nothing left; a quiet Respond chat is only a caveat, as
  its usual state is finished.
  """
  blockers, caveats = [], []
  for job in jobs:
    if run_route is not None:
      if job["source"] == run_route["source"]:
        continue
      if job["kind"] == "respond" and (run_route.get("app_id") is None or job.get("app_id") != run_route["app_id"]):
        continue
    # The platform's held_by opens by naming the holder this line already names; keep what it adds.
    _, _, advice = job["held_by"].partition(" holds it.")
    advice = advice.strip().rstrip(".")
    tail = (f"; its chat is {job['chat_id']}" + (f": {advice[0].lower()}{advice[1:]}" if advice else "")
            if job["kind"] == "review_run" else "")
    routes = ("every merge and every status change" if job["kind"] == "review_run"
              else "a chat-approved merge or status change, and those of the app that started it,")
    refusal = f"the platform refuses {routes} while it does (\"{JOB_BUSY}\")"
    if job["certain"]:
      blockers.append(f"{job['source']} holds the pull request ({job['state']}), and " + refusal + tail)
    elif job["kind"] == "review_run" or job.get("turn_running"):
      blockers.append(f"{job['source']} holds the pull request unless nothing is left to move its chat, which only "
                      "the running platform can tell, and " + refusal + tail)
    else:
      caveats.append(f"{job['source']} may still hold the pull request (whether its chat has a next move is known "
                     f"only to the running platform), and the platform refuses {routes.rstrip(',')} while it does")
  return blockers, caveats


def cited_words(rules, head):
  """What citing the owner's typed message for a merge needs, chat by chat, as the platform checks it."""
  if not rules:
    return ("cite a message the owner typed in the acting chat that covers it (no chat owns a review run of this "
            "pull request, so no review receipt is asked), or ask")
  refused = [rule for rule in rules if not rule["may_cite"]]
  allowed = [rule for rule in rules if rule["may_cite"]]
  parts = ["cite a message the owner typed in the acting chat that covers it, or ask"]
  for rule in refused:
    parts.append(f"chat {str(rule['chat_id'])[:8]} owns review run {rule['run_id']} ({rule['run_mode']}) and "
                 f"{rule['why']}, so the platform refuses a message cited there for merging head {short(head)}: "
                 "use the approval card or the owner's own Merge")
  for rule in allowed:
    parts.append(f"chat {str(rule['chat_id'])[:8]} owns takeover run {rule['run_id']}, whose accepted all-clear "
                 "matches the live head and base, so a message cited there may approve it")
  parts.append("a chat that owns no review run of it needs no review receipt")
  return "; ".join(parts)


def review_blocker(review, head, own=None, base=None):
  """Why the newest independent review is not yet a review of the live head on the live base, or None.

  A moved base needs a fresh independent review of the same head against it before any
  merge (observe_base_advance in app/contribution_review_runs.py; github-workflows).
  """
  if review is None:
    beside = (f"; {own['source']}'s own result for it ({own['state']}) is that run's own verdict, not an "
              "independent review" if own and own["head_sha"] == head else "")
    return (f"no independent review is recorded in this Möbius (a Contribute self-check does not count), "
            f"so head {short(head)} needs one" + beside)
  if not review["matches_live_head"]:
    return (f"the newest independent review covers {short(review['head_sha'])} but the head is now "
            f"{short(head)}, so the live head needs a fresh review")
  if review["verdict"] != "all_clear":
    return f"the independent review of this head says {review['verdict']}, so address it and review again"
  if review.get("base_moved_since"):
    return (f"the independent all-clear of this head was made against base {short(review['base_sha'])} and the base "
            f"is now {short(base)}, so the head needs a fresh independent review against the new base")
  if review["counts"]:
    return None
  if review.get("run_mode") == "review_fix_merge":
    return (f"{review['source']} has not accepted the independent all-clear of this head with passing "
            "tests, so it is not yet evidence for a merge")
  # A private review or review_merge run accepts no receipt: its own result stands beside it.
  item_state = review.get("run_item_state")
  if item_state is None:
    return f"{review['source']} has not reported its own result for this head, so its review is not finished"
  if item_state != "all_clear":
    summary = f" ({review['run_item_summary']})" if review.get("run_item_summary") else ""
    return f"{review['source']} saved its own result for this head as {item_state}{summary}"
  return (f"the independent all-clear in {review['source']} is not its reviewer's latest verdict with passing "
          "tests, so it is not yet evidence for a merge")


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
  required, blockers, policy = value["checks"]["required"], [], None
  rollup = value["checks"].get("rollup_state")
  approvals = value.get("approvals") or []
  waiting = required["running"] + required["not_reported"]
  if not waiting and rollup in ("PENDING", "EXPECTED"):
    waiting = ["checks that are not required"]
  fenced = [attempt for attempt in live_attempts if attempt["fences_head"]]
  if fenced:
    blockers.append(f"{fenced[-1]['source']} already attempted a merge of head {short(head)} "
                    f"({fenced[-1]['state']}) and no guarded route merges that head again, so only a repaired "
                    "successor head with a fresh independent review may merge")
  auto = value.get("auto_merge") is True
  if state == "draft":
    ready = standing_words([item for item in approvals if item.get("status_action") == "ready"], head,
                           "marking ready")
    refused = cited_refusals(approvals, head, "ready")
    if auto:
      # The ready action refuses while auto-merge is armed (_no_auto_merge in contribution_pull_status).
      blockers.append("it is a draft with auto-merge on, and the platform refuses marking it ready until auto-merge "
                      "is turned off on GitHub (opening it could merge it straight away)"
                      + (f", even though {ready}" if ready else "") + (f"; {refused}" if refused else ""))
    else:
      blockers.append("it is a draft, and " + (ready if ready else "marking it ready needs approval")
                      + (f"; {refused}" if refused else ""))
  gate = gate_blockers(value, waiting)
  blockers += gate
  verdict_notes = "".join(
    f"; {item['source']}'s proposed verdict ({str(item['verdict']['event']).lower()}) waits for the owner to submit "
    "it in Contribute, so do not ask again"
    for item in approvals if item.get("kind") == "review_run" and not item["covers_merge"]
    and item["head_sha"] == head and (item.get("verdict") or {}).get("waits_for_owner"))
  if auto and state != "draft":
    # GitHub merges on its own once its own requirements pass; nothing here needs sending.
    if blockers:
      return ("Blocked: " + "; ".join(blockers) + f"; auto-merge is on, so GitHub merges head {short(head)} once "
              "these clear" + verdict_notes + "." + GUIDANCE)
    if waiting:
      return (f"Auto-merge is on: GitHub merges head {short(head)} once its requirements pass (still pending: "
              f"{', '.join(waiting)}); nothing needs sending, so do not merge it another way meanwhile"
              + verdict_notes + "." + GUIDANCE)
    return (f"Auto-merge is on and nothing GitHub reads is failing or pending, so GitHub should merge head "
            f"{short(head)} on its own; read again before merging it another way" + verdict_notes + "." + GUIDANCE)

  # Who could merge the live head. A review_merge run merges on its own all-clear
  # and only on the base it pinned (assert_current_base); a chat merge card
  # (merge_exact_pull) needs no review of its own.
  base = value["base"]
  runs = [item for item in approvals if item.get("kind") == "review_run" and item["covers_merge"]
          and item["head_sha"] == head]
  on_base = [item for item in runs if item.get("base_sha") == base["sha"] and item.get("base_ref") == base["ref"]]
  run_ready = [item for item in on_base if item["applies_to_live_head"]]
  run_waiting = [item for item in on_base if not item["applies_to_live_head"] and item.get("waiting")]
  base_moved = [item for item in runs if item not in on_base and (item["applies_to_live_head"] or item.get("waiting"))]
  cards = [item for item in approvals if item.get("kind") != "review_run" and item["covers_merge"]]
  card_ready = [item for item in cards if item["applies_to_live_head"]]
  review = value.get("review")
  changes = value.get("changes_requested_by") or []
  approved_here = value.get("approved_at_head_by") or []
  # The review run's merge asks the PR machine's not_ready_to_merge: a writer other than the author approved
  # this head and no change request stands. A chat merge card (merge_exact_pull) asks neither.
  run_gate_ok = bool(approved_here) and not changes
  # A ready run merges by itself unless its own gate fails where an applying card does not; then the card;
  # a run waiting only on the owner's public step after that.
  if run_ready and (run_gate_ok or not card_ready):
    run_route = run_ready[-1]
  elif card_ready:
    run_route = None
  else:
    run_route = run_waiting[-1] if run_waiting else None
  run_only = run_route is not None and not card_ready
  # Another agent's job on the pull request refuses every route; a review run's own merge leaves out its own job.
  held, caveats = job_blockers(value.get("jobs") or [], run_route if run_route is not None and run_only else None)
  blockers[:0] = held
  if run_route is None:
    if base_moved and not card_ready:
      moved = base_moved[-1]
      blockers.append(f"{moved['source']} pinned base {short(moved['base_sha'])} and the base is now "
                      f"{short(base['sha'])}; it merges only on its pinned base, so it needs a fresh review of the new base")
    # A merging run whose last result is not all clear merges once its own chat reports again.
    resumable = [item for item in on_base if item.get("resumable")] if not card_ready else []
    if resumable:
      blockers.append(f"{resumable[-1]['source']} merges this head on its own all-clear, and "
                      + resumable[-1]["blocker"])
    # The review Möbius agents ask for before any other merge: an independent one of the live head.
    # That is the development skill's policy, not a refusal: the guarded routes merge with a card without it.
    problem = review_blocker(review, head, value.get("run_result"), base["sha"])
    if problem:
      policy = ("any other merge also needs an independent review: " if resumable else "") + problem
  elif run_route.get("waiting"):
    blockers.append(f"{run_route['source']} merges head {short(head)} once this clears: {run_route['waiting']} "
                    "(only the owner does that, so do not ask again)")
  if run_only:
    # The review run's merge asks the PR machine's not_ready_to_merge, which needs an approval
    # of this head by a writer other than the author and refuses any standing change request.
    # Submitting a proposed approval that waits for the owner is that writer's approval.
    if not approved_here and not run_route.get("waiting"):
      older = value.get("approved_older_by") or []
      blockers.append(("the review run's merge needs a writer's approval of this head, and "
                       + (f"{', '.join(older)} approved only an older version (it counts only when the platform "
                          "finds the same change at this head)" if older else "nobody has approved it yet")))
    if changes:
      blockers.append(f"{', '.join(changes)} asked for changes and has not approved since, so the review run's "
                      "merge is refused while that request stands")
  # A review_merge run on this head that cannot merge it says why in its own saved words.
  stuck = [item for item in runs if item is not run_route and item.get("blocker") and not item.get("waiting")
           and item not in base_moved and not item.get("resumable")]
  note = (f"; {stuck[-1]['source']} has not merged it: {stuck[-1]['blocker']}"
          if stuck and run_route is None and not card_ready else "")
  note += verdict_notes
  # A card a quoted message approved that the platform refuses only until the pending checks pass applies then.
  checks_wait = [item for item in cards if item.get("cited_waits_for_checks") and item["head_sha"] == head]
  checks_wait = checks_wait if waiting and not card_ready and run_route is None else []
  refused = cited_refusals(approvals, head, "merge") if not card_ready and run_route is None else None
  pending = f"; checks are also still pending ({', '.join(waiting)})" if waiting else ""
  # A card waiting only on checks is named as applying once they pass, unless something else blocks it too.
  if refused and (blockers or not checks_wait):
    note += f"; {refused}"
  if blockers:
    also = f"; Möbius agents' review policy also asks for an independent review first: {policy}" if policy else ""
    return "Blocked: " + "; ".join(blockers) + pending + also + note + "." + GUIDANCE

  own = bool(value.get("author")) and value.get("author") == value.get("viewer")
  takeovers = [item for item in approvals
               if item.get("kind") == "review_run" and item["action"] == TAKEOVER_ACTION and item["head_sha"] == head]
  keyed = [item for item in approvals if item.get("kind") == "work_key_card" and item.get("status_action") == "merge"]
  card_words = standing_words(cards + keyed, head, "merging")
  if run_route is not None:
    resend = (f", once that chat sends its all-clear again ({run_route['resend']})" if run_route.get("resend") else "")
    approval = (f"then the guarded merge route may merge head {short(head)}: {run_route['source']} "
                f"({run_route['granted_by']}) covers this head on its pinned base, and only its own chat "
                f"({str(run_route['chat_id'])[:8]}) can use it{resend}")
  elif card_ready:
    approval = "then the guarded merge route may merge: " + card_words
  elif checks_wait:
    approval = (f"then {checks_wait[-1]['source']}, approved by a quoted owner message, applies once every check on "
                f"head {short(head)} has passed, and only its own chat ({str(checks_wait[-1]['chat_id'])[:8]}) can "
                "use it, so do not cite another message")
  elif card_words:
    approval = "then " + card_words
  elif not own:
    approval = (f"then merging head {short(head)} needs the owner's approval card: none recorded here applies "
                "to it, and a cited message covers only the connected account's own pull request")
  elif not waiting and rollup != "SUCCESS":
    approval = (f"then merging head {short(head)} needs the owner's approval card: none recorded here applies "
                "to it, and a cited message needs every check on the head passed (none registered is not enough)")
  else:
    approval = (f"then merging head {short(head)} needs the owner's approval: none recorded here applies to it, "
                "so once every check on the head passed, " + cited_words(value.get("cited_message") or [], head))
  if takeovers and run_route is None and not card_ready:
    approval += (f"; {takeovers[-1]['source']} is a takeover, which never merges: its all-clear only readies "
                 "the owner's own Merge")
  if changes and not run_only:
    approval += f"; {', '.join(changes)} asked for changes and has not approved since"
  if run_route is not None and review and review["matches_live_head"] and review["verdict"] != "all_clear":
    approval += (f"; note that {review['source']} independently says {review['verdict']} on this head, "
                 "which the run's own merge does not ask")
  approval += note + "".join("; " + caveat for caveat in caveats)
  if policy:
    return (f"Review first ({POLICY}): " + policy + pending + "; " + approval + "." + GUIDANCE)
  if waiting:
    return "Wait for checks (" + ", ".join(waiting) + "); " + approval + "." + GUIDANCE
  if run_route is not None:
    evidence = f"{run_route['source']}'s own all-clear of the live head stands on its pinned base"
  elif review.get("run_mode") == "review_fix_merge":
    evidence = f"the live head has an independent all-clear that {review['source']} accepted"
  else:
    evidence = (f"the live head has an independent all-clear (its reviewer's latest, with passing tests) beside "
                f"{review['source']}'s own all-clear")
  return f"Ready: no check is failing or pending and {evidence}; " + approval + "." + GUIDANCE


def render(value):
  lines = [f"{value['repo']}#{value['number']} · {value.get('state', 'state unknown')} · as of {value['as_of']}"]
  if value.get("title"):
    lines.append("  " + untrusted(value["title"], 160, "the title its author wrote"))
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
      if group == "not_reported" and not checks["required_list_readable"]:
        parts.append("not reported yet unknown")
        continue
      parts.append(f"{len(names)} {'not reported yet' if group == 'not_reported' else group}" + (f" ({', '.join(names)})" if names and group != "passed" else ""))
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
    own = value.get("run_result")
    if review is None:
      lines.append("Review   no independent review recorded in this Möbius"
                   + (f"; {own['source']}'s own result {own['state']} at {short(own['head_sha'])} is shown but not "
                      "counted: it is the run's own verdict, merge evidence only for a review_merge run's own merge"
                      if own else ""))
    else:
      matches = {True: "matches the live head", False: "does NOT match the live head", None: "live head unknown"}
      accepted = "" if review["verdict"] != "all_clear" or review["counts"] else " (does not count yet)"
      lines.append(f"Review   independent {review['verdict']}{accepted} at {short(review['head_sha'])} against base "
                   f"{short(review['base_sha'])} ({review['source']}, run started {str(review['at'])[:16]}) · "
                   f"{matches[review['matches_live_head']]}" + (" · base moved since" if review.get("base_moved_since") else ""))
    check = value.get("self_check")
    if check:
      outcome = check["verdict"] or f"{check['state']} (in progress, no verdict yet)"
      lines.append(f"Self     Contribute self-check {outcome} at {short(check['head_sha'])} ({str(check['at'])[:16]}); "
                   "shown for context, never counts as the review")
    approvals = value["approvals"]
    lines.append("Approvals" + ("" if approvals else "  none found among the kinds checked: "
                                + ", ".join(value.get("approval_kinds_checked") or [])))
    live = (value.get("head") or {}).get("sha")
    # The newest eight, plus any older one that still applies to the live head.
    shown = [item for index, item in enumerate(approvals)
             if index >= len(approvals) - 8 or item["applies_to_live_head"]]
    for item in shown:
      verdict = item.get("verdict")
      if verdict:
        item = {**item, "status": item["status"] + f" · proposed verdict {str(verdict['event']).lower()} "
                f"{verdict['state']}" + (" (waits for the owner)" if verdict["waits_for_owner"] else "")}
      lines.append(f"  - {item['status']} · {item['action']} · head {short(item['head_sha'])} · "
                   f"{approval_scope(item, live, value.get('state'))} · {item['source']} (chat {str(item['chat_id'])[:8]})")
    if len(approvals) > len(shown):
      lines.append(f"  ({len(approvals) - len(shown)} older approvals in --json)")
    jobs = value.get("jobs") or []
    lines.append("Jobs     " + ("; ".join(
      f"{job['source']} (chat {str(job['chat_id'])[:8]}) " + (f"holds it ({job['state']})" if job["certain"]
                                                              else "may hold it (only the running platform can tell)")
      for job in jobs) if jobs else "no agent job holds it"))
    for rule in value.get("cited_message") or []:
      lines.append(f"Cite     chat {str(rule['chat_id'])[:8]} (review run {rule['run_id']}): "
                   + ("a cited message may approve a merge or ready" if rule["may_cite"]
                      else f"a cited message is refused: {rule['why']}"))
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
