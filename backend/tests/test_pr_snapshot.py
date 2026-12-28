"""Hermetic contract tests for the PR decision snapshot (no network, auth or live database)."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
HEAD = "a" * 40
OLD_HEAD = "b" * 40
BASE = "c" * 40
OLD_BASE = "d" * 40
MERGE = "e" * 40
PR_ID = "PR_test_node_7"


def load_script():
    spec = importlib.util.spec_from_file_location("pr_snapshot", SCRIPTS / "pr-snapshot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(name, status="COMPLETED", conclusion="SUCCESS", required=True):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion, "isRequired": required}


def pull(state="OPEN", *, head=HEAD, draft=False, mergeable="MERGEABLE", merge_state="CLEAN", checks=None,
         required=("backend", "privacy"), queue_entry=None, removals=(), review_decision=None, rules=(None,), **extra):
    nodes = [check("backend"), check("privacy"), check("lint", required=False)] if checks is None else checks
    return {"data": {"viewer": {"login": "owner"}, "repository": {
        "nameWithOwner": "Owner/Repo", "defaultBranchRef": {"name": "main"}, "mergeQueue": {"id": "MQ"},
        "pullRequest": {
            "id": PR_ID, "number": 7, "title": "Fix a thing", "url": "https://github.com/owner/repo/pull/7",
            "state": state, "isDraft": draft, "author": {"login": "owner"},
            "headRefName": "fix/thing", "headRefOid": head, "baseRefName": "main",
            "mergeable": mergeable, "mergeStateStatus": merge_state, "reviewDecision": review_decision,
            "mergeCommit": {"oid": MERGE} if state == "MERGED" else None,
            "mergedAt": None, "closedAt": None,
            "isInMergeQueue": queue_entry is not None, "mergeQueueEntry": queue_entry,
            "autoMergeRequest": None,
            "baseRef": {"target": {"oid": BASE}, "rules": {"totalCount": len(rules), "nodes": [
                            {"parameters": {"requiredStatusChecks": [{"context": name}]}} if name else {"parameters": {}}
                            for name in rules]},
                        "refUpdateRule": None if required is None else {"requiredStatusCheckContexts": list(required)}},
            "timelineItems": {"nodes": [{"__typename": "RemovedFromMergeQueueEvent", "createdAt": at, "reason": reason}
                                        for at, reason in removals]},
            "commits": {"nodes": [{"commit": {"oid": head, "statusCheckRollup": {"contexts": {
                "totalCount": len(nodes), "nodes": nodes}}}}]},
            **extra,
        }}}}


COMPARE = {"data": {"repository": {"ref": {"target": {"oid": BASE}, "compare": {"behindBy": 3, "aheadBy": 1}}}}}


def binding(action, body):
    canonical = json.dumps({"v": 1, "action": action, "body": body}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def make_db(path, *, review_head=HEAD, verdict="all_clear", grant_head=None, merge_approval_head=None,
            approval_status="answered", attempts=(), mode="review_fix_merge", stopped=False, claim="held",
            replaced=False, answered_by="owner", review_base=OLD_BASE, repo="owner/repo"):
    con = sqlite3.connect(path)
    con.executescript("""
      CREATE TABLE apps (id INTEGER, slug TEXT, deleted_at TEXT);
      CREATE TABLE contribution_review_runs (id TEXT, mode TEXT, chat_id TEXT, created_at TEXT,
        targets_json TEXT, outcomes_json TEXT);
      CREATE TABLE owner_input_requests (id TEXT, chat_id TEXT, key TEXT, status TEXT, spec_json TEXT,
        answer_json TEXT, outcome_json TEXT, created_at TEXT, answered_by TEXT, revision INTEGER, answered_revision INTEGER);
      CREATE TABLE agent_work_claims (work_key TEXT, acquisition_id TEXT, owner_chat_id TEXT, released_at TEXT, completed_at TEXT);
      CREATE TABLE contribution_direct_merge_attempts (work_key TEXT, state TEXT, armed_at TEXT);
    """)
    if review_head:
        target = {"repo": repo, "number": 7, "head_sha": grant_head or review_head, "base_sha": review_base,
                  "approval": {"source": "chat", "chat_id": "chat-run"}}
        outcome = {"state": verdict, "head_sha": review_head, "reviewed_base_sha": review_base,
                   "independent_reviews": [{"head_sha": review_head, "base_sha": review_base, "state": verdict}]}
        con.execute("INSERT INTO contribution_review_runs VALUES (?,?,?,?,?,?)", (
            "run-1", mode, "chat-run", "2026-12-20 10:00:00",
            json.dumps([target]), json.dumps({
                f"{repo}#7": outcome, **({"_review_stop": {"state": "requested"}} if stopped else {})})))
    if merge_approval_head:
        body = {"repo": "owner/repo", "number": 7, "head_sha": merge_approval_head, "method": None}
        spec = {"kind": "approval", "prompt": "Add owner/repo#7 to the merge queue",
                "github_identity": {"repo": "owner/repo", "pr_id": PR_ID}, "platform_status": binding("merge", body),
                "work_key": "pr-status:x", "acquisition": "claim-1"}
        answered = approval_status == "answered"
        rows = [("approval-1", approval_status, "2026-12-21 10:00:00")]
        if replaced:
            rows.append(("approval-2", "withdrawn", "2026-12-21 11:00:00"))
        for row_id, status, at in rows:
            con.execute("INSERT INTO owner_input_requests VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                row_id, "chat-ask", "pr-status-x", status, json.dumps(spec),
                json.dumps({"selected": ["0"]}) if answered else None, None, at,
                answered_by if answered else None, 1, 1 if answered else None))
        con.execute("INSERT INTO agent_work_claims VALUES (?,?,?,?,?)", (
            "pr-status:x", "claim-1", "chat-ask", "2026-12-21 12:00:00" if claim == "released" else None, None))
    for head, state in attempts:
        con.execute("INSERT INTO contribution_direct_merge_attempts VALUES (?,?,?)",
                    (f"github:owner/repo:pr:7:{head}:merge", state, "2026-12-21T10:00:00Z"))
    con.commit()
    con.close()
    return path


def run(tmp_path, value=None, *, db=None, json_out=True, compare=COMPARE):
    value = pull() if value is None else value
    (tmp_path / "pull.json").write_text(value if isinstance(value, str) else json.dumps(value))
    (tmp_path / "compare.json").write_text(json.dumps(compare))
    (tmp_path / "calls.log").write_text("")
    gh = tmp_path / "gh"
    gh.write_text("""#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
assert args[:2] == ['api', 'graphql'], args
query = next(a for a in args if a.startswith('query='))[len('query='):].strip()
assert query.startswith('query(') and 'mutation' not in query, query
with open(os.path.join(os.environ['FIXTURES'], 'calls.log'), 'a') as log:
    log.write('compare\\n' if 'compare(' in query else 'pull\\n')
text = open(os.path.join(os.environ['FIXTURES'], 'compare.json' if 'compare(' in query else 'pull.json')).read()
if text == 'FAIL':
    print('secret auth diagnostic', file=sys.stderr)
    sys.exit(1)
print(text)
""")
    gh.chmod(0o755)
    db = db or make_db(tmp_path / f"mobius-{len(list(tmp_path.glob('mobius-*.db')))}.db")
    ledger = tmp_path / "ledger"
    ledger.mkdir(exist_ok=True)
    env = {**os.environ, "FIXTURES": str(tmp_path), "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    command = [str(SCRIPTS / "pr-snapshot.sh"), *(["--json"] if json_out else []), "--db", str(db),
               "--ledger-dir", str(ledger), "owner/repo", "7"]
    process = subprocess.run(command, text=True, capture_output=True, env=env, timeout=20)
    calls = (tmp_path / "calls.log").read_text().split()
    return process, (json.loads(process.stdout) if json_out and process.stdout else None), calls


def test_reviewed_live_head_with_an_applying_approval_points_at_the_guarded_merge(tmp_path):
    db = make_db(tmp_path / "m.db", merge_approval_head=HEAD)
    process, value, calls = run(tmp_path, db=db)
    assert process.returncode == 0, process.stderr
    assert calls == ["pull", "compare"]
    assert value["state"] == "open" and value["head"]["sha"] == HEAD and value["behind_by"] == 3
    assert value["review"]["matches_live_head"] is True and value["review"]["base_moved_since"] is True
    approval = next(item for item in value["approvals"] if item["source"] == "chat approval approval-1")
    assert approval["applies_to_live_head"] is True and approval["head_sha"] == HEAD
    assert value["next_step"].startswith("Ready:") and "guarded merge route may merge" in value["next_step"]
    assert value["next_step"].endswith("grants no approval.")


def test_head_moved_after_review_needs_a_fresh_review_and_old_approvals_stop_applying(tmp_path):
    db = make_db(tmp_path / "m.db", review_head=OLD_HEAD, merge_approval_head=OLD_HEAD)
    process, value, _ = run(tmp_path, db=db)
    assert process.returncode == 0
    assert value["review"]["head_sha"] == OLD_HEAD and value["review"]["matches_live_head"] is False
    assert all(item["applies_to_live_head"] is False for item in value["approvals"])
    old = next(item for item in value["approvals"] if item["source"] == "chat approval approval-1")
    assert old["head_sha"] == OLD_HEAD
    assert value["next_step"].startswith("Blocked:") and "needs a fresh review" in value["next_step"]


def test_no_applying_approval_names_the_owner_and_an_open_request_is_not_asked_twice(tmp_path):
    # A plain review run's consent covers no merge.
    db = make_db(tmp_path / "review.db", mode="review")
    process, value, _ = run(tmp_path, db=db)
    assert "needs the owner's approval" in value["next_step"] and "cite a message the owner typed" in value["next_step"]
    db = make_db(tmp_path / "open.db", merge_approval_head=HEAD, approval_status="open", mode="review")
    process, value, _ = run(tmp_path, db=db)
    assert "already open for the owner" in value["next_step"] and "do not ask again" in value["next_step"]


def test_failed_github_read_is_unknown_without_api_text_and_still_shows_local_records(tmp_path):
    process, value, _ = run(tmp_path, "FAIL")
    assert process.returncode == 2 and "secret" not in process.stdout + process.stderr
    assert value["next_step"].startswith("Unknown: GitHub:") and value["next_step"].endswith("grants no approval.")
    assert value["review"]["head_sha"] == HEAD and value["review"]["matches_live_head"] is None
    assert all(item["applies_to_live_head"] is None for item in value["approvals"])
    text, _, _ = run(tmp_path, "FAIL", json_out=False)
    assert "Next step: Unknown" in text.stdout and "live head unknown" in text.stdout


@pytest.mark.parametrize("value", [
    "{bad",
    json.dumps({"data": {"repository": {"pullRequest": None}}}),
    json.dumps(pull(head="not-a-sha")),
    json.dumps(pull(state="SOMETHING_NEW")),
    json.dumps(pull(isDraft="yes")),
])
def test_malformed_github_evidence_is_a_read_failure(tmp_path, value):
    process, result, _ = run(tmp_path, value)
    assert process.returncode == 2 and result["next_step"].startswith("Unknown:")


def test_failed_compare_and_unreadable_records_are_unknown(tmp_path):
    process, value, _ = run(tmp_path, compare="FAIL")
    assert process.returncode == 2 and "GitHub compare" in value["next_step"] and value["behind_by"] is None
    process, value, _ = run(tmp_path, db=tmp_path / "missing.db")
    assert process.returncode == 2 and "Möbius records" in value["next_step"] and "review" not in value


def test_required_checks_are_grouped_and_a_failure_blocks(tmp_path):
    checks = [check("backend", conclusion="FAILURE"), check("privacy", status="IN_PROGRESS", conclusion=None),
              check("frontend", conclusion="SKIPPED"), check("lint", conclusion="FAILURE", required=False),
              {"__typename": "StatusContext", "context": "ci/legacy", "state": "SUCCESS", "isRequired": True}]
    process, value, _ = run(tmp_path, pull(checks=checks, required=("backend", "privacy", "frontend", "upgrade", "ci/legacy")))
    assert value["checks"]["required"] == {"passed": ["ci/legacy"], "failed": ["backend"], "running": ["privacy"],
                                           "skipped": ["frontend"], "never_ran": ["upgrade"]}
    assert value["checks"]["other"]["failed"] == 1
    assert value["next_step"].startswith("Blocked: required checks failed: backend")
    assert "also still pending (privacy, upgrade)" in value["next_step"]


def test_running_checks_wait_and_unreadable_required_list_is_unknown(tmp_path):
    process, value, _ = run(tmp_path, pull(checks=[check("backend"), check("privacy", status="QUEUED", conclusion=None)]),
                            db=make_db(tmp_path / "m.db", review_base=BASE))
    assert value["next_step"].startswith("Wait for required checks (privacy)")
    unread = pull()
    del unread["data"]["repository"]["pullRequest"]["baseRef"]["refUpdateRule"]
    process, value, _ = run(tmp_path, unread)
    assert value["checks"]["required_list_readable"] is False and value["next_step"].startswith("Unknown:")


def test_unsettled_mergeability_is_unknown_not_ready(tmp_path):
    process, value, _ = run(tmp_path, pull(mergeable="UNKNOWN"))
    assert process.returncode == 0 and value["next_step"].startswith("Unknown:")
    assert "mergeability" in value["next_step"]


def test_merge_queue_position_and_last_removal_are_reported(tmp_path):
    entry = {"position": 2, "state": "QUEUED", "enqueuedAt": "2026-12-28T09:00:00Z"}
    process, value, _ = run(tmp_path, pull(queue_entry=entry, removals=[("2026-12-27T09:00:00Z", "failed checks")]))
    assert value["merge_queue"]["position"] == 2
    assert value["merge_queue"]["last_removal"] == {"at": "2026-12-27T09:00:00Z", "reason": "failed checks"}
    assert "position 2" in value["next_step"] and "do not enqueue or merge again" in value["next_step"]


def test_an_unsettled_merge_attempt_is_observed_never_resent(tmp_path):
    db = make_db(tmp_path / "m.db", attempts=[(HEAD, "unknown")])
    process, value, _ = run(tmp_path, db=db)
    assert "never send it again" in value["next_step"]


def test_merged_and_closed_pull_requests_skip_the_compare(tmp_path):
    process, value, calls = run(tmp_path, pull("MERGED"))
    assert calls == ["pull"] and value["next_step"].startswith("Nothing to do: merged as " + MERGE[:12])
    assert not any(item["applies_to_live_head"] for item in value["approvals"])
    process, value, _ = run(tmp_path, pull("CLOSED"))
    assert value["next_step"].startswith("Closed without merging")


def test_draft_is_blocked_on_marking_ready(tmp_path):
    process, value, _ = run(tmp_path, pull(draft=True))
    assert value["state"] == "draft" and "it is a draft" in value["next_step"]


def test_snapshot_writes_nothing_to_the_database(tmp_path):
    db = make_db(tmp_path / "m.db", merge_approval_head=HEAD)
    before = db.read_bytes()
    run(tmp_path, db=db)
    assert db.read_bytes() == before and not Path(str(db) + "-journal").exists()


def test_text_output_is_dated_and_names_the_review_and_approvals(tmp_path):
    db = make_db(tmp_path / "m.db", merge_approval_head=HEAD)
    process, _, _ = run(tmp_path, db=db, json_out=False)
    lines = process.stdout.splitlines()
    assert lines[0].startswith("owner/repo#7 · open · as of 20")
    assert any(line.startswith("Review   all_clear at " + HEAD[:12]) and "matches the live head" in line for line in lines)
    assert any("applies to the live head" in line for line in lines)
    assert lines[-1].startswith("Next step: Ready:") and lines[-1].endswith("grants no approval.")


def test_a_waiting_request_for_the_live_head_does_not_read_as_another_version(tmp_path):
    db = make_db(tmp_path / "open.db", merge_approval_head=HEAD, approval_status="open", mode="review")
    text, _, _ = run(tmp_path, db=db, json_out=False)
    waiting = next(line for line in text.stdout.splitlines() if "waiting for the owner" in line)
    assert "for the live head, but not an approval to act on now" in waiting
    db = make_db(tmp_path / "old.db", merge_approval_head=OLD_HEAD)
    text, _, _ = run(tmp_path, db=db, json_out=False)
    assert "chat approval approval-1" in next(line for line in text.stdout.splitlines() if "for another version" in line)


@pytest.mark.parametrize("made, label", [
    ({"replaced": True}, "a later request replaced it"),
    ({"claim": "released"}, "no longer holds the action"),
    ({"answered_by": "agent"}, "not a current answer by the owner"),
])
def test_an_approval_the_apply_route_would_refuse_never_applies(tmp_path, made, label):
    db = make_db(tmp_path / "m.db", merge_approval_head=HEAD, mode="review", **made)
    _, value, _ = run(tmp_path, db=db)
    approval = next(item for item in value["approvals"] if item["source"] == "chat approval approval-1")
    assert approval["applies_to_live_head"] is False and label in approval["status"]
    assert "needs the owner's approval" in value["next_step"]


def test_a_stopped_or_released_run_grants_nothing(tmp_path):
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "live.db", review_base=BASE))
    assert "covers this head" in value["next_step"]
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "stopped.db", review_base=BASE, stopped=True))
    assert [item["applies_to_live_head"] for item in value["approvals"]] == [False]
    assert "needs the owner's approval" in value["next_step"]


def test_a_moved_base_blocks_a_run_that_pins_it_and_is_named_for_a_chat_approval(tmp_path):
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "run.db"))
    assert value["next_step"].startswith("Blocked: its base moved since the review")
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "chat.db", merge_approval_head=HEAD, mode="review"))
    assert value["next_step"].startswith("Ready:") and "its base moved since the review" in value["next_step"]


def test_a_check_only_a_ruleset_requires_counts(tmp_path):
    _, value, _ = run(tmp_path, pull(rules=(None, "security")))
    assert value["checks"]["required"]["never_ran"] == ["security"]
    assert value["next_step"].startswith(("Wait for required checks (security)", "Blocked:"))
    _, value, _ = run(tmp_path, pull(rules=("security",), checks=[
        check("backend"), check("privacy"), check("security", required=False)]))
    assert value["checks"]["required"]["never_ran"] == ["security"]  # another source's check with that name
    _, value, _ = run(tmp_path, pull(required=None, rules=("security",)))  # no branch protection at all
    assert value["checks"]["required"]["never_ran"] == ["security"] and value["checks"]["required_list_readable"]
    unread = pull()
    unread["data"]["repository"]["pullRequest"]["baseRef"]["rules"]["totalCount"] = 101
    _, value, _ = run(tmp_path, unread)
    assert value["next_step"].startswith("Unknown:")


def test_records_under_a_renamed_repositorys_new_name_are_found(tmp_path):
    renamed = pull()
    renamed["data"]["repository"]["nameWithOwner"] = "Owner/New-Name"
    _, value, _ = run(tmp_path, renamed, db=make_db(tmp_path / "m.db", repo="owner/new-name"))
    assert value["review"]["matches_live_head"] is True


def test_status_binding_matches_the_platform_chat_status_binding():
    from app.routes.contribution_reviews import CHAT_STATUS_MODELS, ChatStatusIntent, _chat_status_binding
    script = load_script()
    for action, payload in (("merge", {"repo": "owner/repo", "number": 7, "head_sha": HEAD}),
                            ("merge", {"repo": "owner/repo", "number": 7, "head_sha": HEAD, "method": "squash"}),
                            ("ready", {"repo": "owner/repo", "number": 7, "head_sha": HEAD})):
        intent = ChatStatusIntent(action=action, payload=payload)
        platform = _chat_status_binding(intent, CHAT_STATUS_MODELS[action].model_validate(payload))
        assert script.match_status_binding(platform, ["owner/repo"], 7, [OLD_HEAD, HEAD]) == (action, HEAD)
