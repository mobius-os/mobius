"""Hermetic contract tests for the PR decision snapshot (no network, auth or live database)."""

import hashlib
import importlib.util
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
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
         required=("backend", "privacy"), queue_entry=None, removals=(), review_decision=None, rules=(None,),
         rollup="derived", opinions=(), **extra):
    nodes = [check("backend"), check("privacy"), check("lint", required=False)] if checks is None else checks
    if rollup == "derived":  # GitHub's overall state across every check, as the fixture's checks imply
        runs = [node for node in nodes if node["__typename"] == "CheckRun"]
        rollup = ("FAILURE" if any(node["conclusion"] in ("FAILURE", "CANCELLED") for node in runs)
                  else "PENDING" if any(node["status"] != "COMPLETED" for node in runs) else "SUCCESS")
    return {"data": {"viewer": {"login": "owner"}, "repository": {
        "nameWithOwner": "Owner/Repo", "defaultBranchRef": {"name": "main"}, "mergeQueue": {"id": "MQ"},
        "pullRequest": {
            "id": PR_ID, "number": 7, "title": "Fix a thing", "url": "https://github.com/owner/repo/pull/7",
            "state": state, "isDraft": draft, "author": {"login": "owner"},
            "headRefName": "fix/thing", "headRefOid": head, "baseRefName": "main",
            "mergeable": mergeable, "mergeStateStatus": merge_state, "reviewDecision": review_decision,
            "latestOpinionatedReviews": {"totalCount": len(opinions), "nodes": list(opinions)},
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
            "commits": {"nodes": [{"commit": {"oid": head, "statusCheckRollup": None if rollup is None else {
                "state": rollup, "contexts": {"totalCount": len(nodes), "nodes": nodes}}}}]},
            **extra,
        }}}}


COMPARE = {"data": {"repository": {"ref": {"target": {"oid": BASE}, "compare": {"behindBy": 3, "aheadBy": 1}}}}}


def binding(action, body):
    canonical = json.dumps({"v": 1, "action": action, "body": body}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def receipt(head, base, state="all_clear", *, rid="receipt-1", delegation="reviewer-1", tests_passed=True, **extra):
    return {"id": rid, "head_sha": head, "base_sha": base, "state": state, "tests_passed": tests_passed,
            "delegation_id": delegation, **extra}


def item(head, base, state="all_clear", **extra):
    """A review-run item whose run accepted one independent receipt for its head and base."""
    first = receipt(head, base, state)
    return {"state": state, "head_sha": head, "reviewed_base_sha": base, "independent_receipt_id": first["id"],
            "tests_passed": True, "independent_reviews": [first], **extra}


def make_db(path, *, review_head=HEAD, verdict="all_clear", grant_head=None, merge_approval_head=None,
            approval_status="answered", attempts=(), mode="review_fix_merge", stopped=False, claim="held",
            replaced=False, answered_by="owner", review_base=OLD_BASE, repo="owner/repo", outcome=None,
            options=None, runs=(), approvals=(), claims=()):
    """A database with the platform's own schema (app.models), holding just the rows a test names."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app import models

    engine = create_engine(f"sqlite:///{path}")
    models.Base.metadata.create_all(engine)
    with Session(engine) as db:
        def add_run(run_id, run_mode, outcome_value, at, *, head=None, stop=False, run_options=None):
            target = {"repo": repo, "number": 7, "head_sha": head, "base_sha": review_base,
                      "approval": {"source": "chat", "chat_id": "chat-run"}}
            db.add(models.ContributionReviewRun(
                id=run_id, owner_id=1, request_id=run_id, mode=run_mode, github_actor_id="1",
                options_json=run_options, targets_json=[target], chat_id="chat-run", created_at=at,
                outcomes_json={f"{repo}#7": outcome_value, **({"_review_stop": {"state": "requested"}} if stop else {})}))

        if review_head:
            add_run("run-1", mode, outcome if outcome is not None else item(review_head, review_base, verdict),
                    datetime(2026, 12, 20, 10), head=grant_head or review_head, stop=stopped, run_options=options)
        for index, (run_mode, outcome_value, head) in enumerate(runs, start=2):
            add_run(f"run-{index}", run_mode, outcome_value, datetime(2026, 12, 20, 10 + index), head=head)
        if merge_approval_head:
            body = {"repo": "owner/repo", "number": 7, "head_sha": merge_approval_head, "method": None}
            spec = {"kind": "approval", "prompt": "Add owner/repo#7 to the merge queue",
                    "github_identity": {"repo": "owner/repo", "pr_id": PR_ID}, "platform_status": binding("merge", body),
                    "work_key": "pr-status:x", "acquisition": "claim-1"}
            answered = approval_status == "answered"
            rows = [("approval-1", approval_status, datetime(2026, 12, 21, 10))]
            if replaced:
                rows.append(("approval-2", "withdrawn", datetime(2026, 12, 21, 11)))
            for row_id, status, at in rows:
                db.add(models.OwnerInputRequest(
                    id=row_id, chat_id="chat-ask", key="pr-status-x", status=status, spec_json=spec, revision=1,
                    answer_json={"selected": ["0"]} if answered else None, created_at=at,
                    answered_by=answered_by if answered else None, answered_revision=1 if answered else None))
            db.add(models.AgentWorkClaim(
                id="claim-row", acquisition_id="claim-1", owner_id=1, work_key="pr-status:x", summary="status",
                owner_chat_id="chat-ask", owner_run_id="run-ask",
                released_at=datetime(2026, 12, 21, 12) if claim == "released" else None))
        for row_id, chat_id, key, spec in approvals:
            db.add(models.OwnerInputRequest(
                id=row_id, chat_id=chat_id, key=key, status="answered", spec_json=spec, revision=1,
                answer_json={"selected": ["0"]}, answered_by="owner", answered_revision=1,
                created_at=datetime(2026, 12, 22, 10)))
        for index, (work_key, chat_id, claim_state) in enumerate(claims):
            db.add(models.AgentWorkClaim(
                id=f"claim-{index}", acquisition_id=f"acq-{index}", owner_id=1, work_key=work_key, summary="publish",
                owner_chat_id=chat_id, owner_run_id="run-pub",
                completed_at=datetime(2026, 12, 23, 10) if claim_state == "completed" else None,
                released_at=datetime(2026, 12, 23, 10) if claim_state == "released" else None))
        recent = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for head, state, *armed_at in attempts:
            db.add(models.DirectMergeAttempt(owner_id=1, work_key=f"github:owner/repo:pr:7:{head}:merge",
                                             state=state, armed_at=armed_at[0] if armed_at else recent))
        db.commit()
    engine.dispose()
    return path


def run(tmp_path, value=None, *, db=None, json_out=True, compare=COMPARE, ledger_files=None):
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
    for name, record in (ledger_files or {}).items():
        (ledger / name).write_text(json.dumps(record))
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
    assert value["next_step"].startswith("Wait for checks (privacy)")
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


def test_a_one_tap_merge_past_its_dispatch_window_no_longer_fences(tmp_path):
    old = (datetime.now(timezone.utc) - timedelta(seconds=3700)).strftime("%Y-%m-%dT%H:%M:%SZ")
    db = make_db(tmp_path / "m.db", mode="review", review_base=BASE, attempts=[(HEAD, "attempting", old)])
    _, value, _ = run(tmp_path, db=db)
    assert value["merge_attempts"][0]["pending"] is False
    assert "never send it again" not in value["next_step"] and value["next_step"].startswith("Ready:")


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
    assert any(line.startswith("Review   independent all_clear at " + HEAD[:12]) and "matches the live head" in line for line in lines)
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
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "live.db", mode="review_merge", review_base=BASE))
    assert "review run run-1 covers this head, and only its own chat (chat-run) can use it" in value["next_step"]
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "stopped.db", mode="review_merge", review_base=BASE, stopped=True))
    assert [item["applies_to_live_head"] for item in value["approvals"]] == [False]
    assert "needs the owner's approval" in value["next_step"]


def test_a_moved_base_blocks_a_run_that_pins_it_and_is_named_for_a_chat_approval(tmp_path):
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "run.db", mode="review_merge"))
    assert value["next_step"].startswith("Blocked: its base moved since the review")
    # A takeover never merges, so its base may advance: the owner's own Merge decides.
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "takeover.db", mode="review_fix_merge"))
    assert not value["next_step"].startswith("Blocked:") and "needs the owner's approval" in value["next_step"]
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "chat.db", merge_approval_head=HEAD, mode="review"))
    assert value["next_step"].startswith("Ready:") and "its base moved since the review" in value["next_step"]


def test_a_check_only_a_ruleset_requires_counts(tmp_path):
    _, value, _ = run(tmp_path, pull(rules=(None, "security")))
    assert value["checks"]["required"]["never_ran"] == ["security"]
    assert value["next_step"].startswith(("Wait for checks (security)", "Blocked:"))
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


def record(record_id="rec-1", *, state="all_clear", head=HEAD, number=7, repo="owner/repo", updated="2026-12-22T10:00:00Z",
           reviewed_at="2026-12-22T10:00:00Z"):
    return {"id": record_id, "type": "pr", "repo": repo, "number": number, "updated_at": updated,
            "plan": {"head_sha": head, "base_sha": BASE},
            "quality_review": {"state": state, "reviewed_head_sha": head, "reviewed_at": reviewed_at, "chat_id": "chat-self"}}


def test_a_contribute_self_check_never_counts_as_the_review(tmp_path):
    db = make_db(tmp_path / "none.db", review_head=None)
    _, value, _ = run(tmp_path, db=db, ledger_files={"rec-1.json": record()})
    assert value["review"] is None and value["self_check"]["verdict"] == "all_clear"
    assert value["self_check"]["kind"] == "self_check" and value["self_check"]["counts"] is False
    assert value["next_step"].startswith("Blocked: no independent review") and "self-check does not count" in value["next_step"]
    # A self-check recorded after an independent needs-you of the same head cannot hide it.
    db = make_db(tmp_path / "needs.db", verdict="needs_you", review_base=BASE)
    _, value, _ = run(tmp_path, db=db, ledger_files={"rec-1.json": record(reviewed_at="2026-12-28T10:00:00Z")})
    assert value["review"]["kind"] == "independent" and value["review"]["verdict"] == "needs_you"
    assert "says needs_you" in value["next_step"]


def test_an_unfinished_self_check_carries_no_verdict(tmp_path):
    db = make_db(tmp_path / "m.db", review_base=BASE)
    text, value, _ = run(tmp_path, db=db, ledger_files={"rec-1.json": record(state="reviewing")})
    assert value["self_check"]["verdict"] is None and value["self_check"]["state"] == "reviewing"
    text, _, _ = run(tmp_path, db=db, json_out=False, ledger_files={"rec-1.json": record(state="reviewing")})
    assert "self-check reviewing (in progress, no verdict yet)" in text.stdout


def test_ledger_records_keep_this_pull_requests_newest_record_only(tmp_path):
    script = load_script()
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    for name, value in {"rec-1.json": record(updated="2026-12-22T10:00:00Z"),
                        "rec-1.record.json": record(state="changes_needed", updated="2026-12-23T10:00:00Z"),
                        "rec-2.json": record("rec-2", number=70), "rec-3.json": record("rec-3", repo="owner/other"),
                        "misnamed.json": record("rec-4"), "broken.json": '{"number": 7, "repo": "owner/repo"'}.items():
        (ledger / name).write_text(value if isinstance(value, str) else json.dumps(value))
    found = script.ledger_records(ledger, ["owner/repo"], 7)
    assert [(item["id"], item["quality_review"]["state"]) for item in found] == [("rec-1", "changes_needed")]


def test_a_review_run_merge_attempt_of_the_live_head_is_observed_never_resent(tmp_path):
    pending = {**item(HEAD, BASE), "state": "merge_unknown", "merge_attempted": True,
               "merge_armed_at": "2026-12-21T10:00:00Z"}
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "pending.db", review_base=BASE, outcome=pending))
    assert "already sent (review run run-1)" in value["next_step"] and "never send it again" in value["next_step"]
    removed = item(HEAD, BASE, "needs_you", merge_attempted=True, queue_removal={"head_sha": HEAD})
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "removed.db", review_base=BASE, outcome=removed))
    assert value["next_step"].startswith("Blocked: review run run-1 already attempted a merge of head")
    archived = item(HEAD, BASE, merge_attempts=[{"head_sha": HEAD, "state": "queued", "merge_attempted": True,
                                                 "queue_removal": {"head_sha": HEAD}}])
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "archived.db", review_base=BASE, outcome=archived))
    assert "already attempted a merge of head" in value["next_step"]


def test_only_an_accepted_action_receipt_counts_as_the_independent_review(tmp_path):
    private = item(HEAD, BASE)
    private["independent_reviews"][0]["purpose"] = "private_review"
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "private.db", review_base=BASE, outcome=private))
    assert value["review"] is None and "no independent review" in value["next_step"]
    untested = item(HEAD, BASE)
    untested["independent_reviews"][0]["tests_passed"] = False
    unaccepted = {**item(HEAD, BASE), "state": "reviewing", "independent_receipt_id": None}
    for name, outcome in (("untested", untested), ("unaccepted", unaccepted)):
        _, value, _ = run(tmp_path, db=make_db(tmp_path / f"{name}.db", review_base=BASE, outcome=outcome))
        assert value["review"]["counts"] is False and "has not accepted the independent all-clear" in value["next_step"]
    # A later run's independent needs-you on the same head outranks an older accepted all-clear.
    later = item(HEAD, BASE, "needs_you")
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "later.db", review_base=BASE, runs=[("review", later, HEAD)]))
    assert value["review"]["source"] == "review run run-2" and "says needs_you" in value["next_step"]


def test_the_exact_binding_decides_whether_an_approval_is_a_merge(tmp_path):
    body = {"repo": "owner/repo", "number": 7, "head_sha": HEAD}
    spec = {"kind": "approval", "prompt": "Close owner/repo#7, superseded by the merge of another",
            "github_identity": {"repo": "owner/repo", "pr_id": PR_ID}, "platform_status": binding("close", body),
            "work_key": "pr-status:y", "acquisition": "claim-2"}
    db = make_db(tmp_path / "m.db", mode="review", review_base=BASE, approvals=[("approval-9", "chat-ask", "pr-status-y", spec)])
    _, value, _ = run(tmp_path, db=db)
    close = next(entry for entry in value["approvals"] if entry["source"] == "chat approval approval-9")
    assert close["covers_merge"] is False and close["head_sha"] == HEAD


@pytest.mark.parametrize("proposal, applies", [
    ({"event": "APPROVE", "state": "proposed"}, False),
    ({"event": "APPROVE", "state": "posted", "dismissed_on_github": True}, False),
    ({"event": "COMMENT", "state": "posted"}, False),
    ({"event": "APPROVE", "state": "posted"}, True),
])
def test_a_review_merge_grant_applies_only_after_the_owners_approval_is_posted(tmp_path, proposal, applies):
    db = make_db(tmp_path / "m.db", mode="review_merge", review_base=BASE,
                 options={"post_review": True, "propose_verdict": True}, outcome=item(HEAD, BASE, verdict_proposal=proposal))
    _, value, _ = run(tmp_path, db=db)
    assert value["approvals"][0]["applies_to_live_head"] is applies
    assert ("guarded merge route may merge" in value["next_step"]) is applies


def test_a_run_whose_pull_request_was_closed_unmerged_grants_nothing(tmp_path):
    closed = item(HEAD, BASE, pr_closed_unmerged={"attempted_head_sha": HEAD})
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "m.db", review_base=BASE, outcome=closed))
    assert value["approvals"][0]["applies_to_live_head"] is False and "closed" in value["approvals"][0]["status"]
    moved = item(HEAD, BASE, merge_attempted=True, head_moved={"attempted_head_sha": HEAD})
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "moved.db", review_base=BASE, outcome=moved))
    status = value["approvals"][0]["status"]
    assert "the head it was to merge moved" in status and "merged or closed" not in status


def test_a_run_merges_only_on_its_own_accepted_review(tmp_path):
    # run-1 reviewed the head but may not merge; run-2 may merge but has no review yet.
    db = make_db(tmp_path / "m.db", mode="review", review_base=BASE,
                 runs=[("review_merge", {"state": "reviewing", "head_sha": HEAD}, HEAD)])
    _, value, _ = run(tmp_path, db=db)
    assert value["review"]["source"] == "review run run-1" and value["review"]["counts"] is True
    second = next(entry for entry in value["approvals"] if entry["source"] == "review run run-2")
    assert second["applies_to_live_head"] is False and "has not accepted its own" in second["status"]
    assert "guarded merge route may merge" not in value["next_step"]


def test_approvals_on_a_merged_pull_request_read_as_over(tmp_path):
    text, _, _ = run(tmp_path, pull("MERGED"), json_out=False)
    approval = next(line for line in text.stdout.splitlines() if line.startswith("  - "))
    assert "the pull request is merged" in approval and "another version" not in approval


def test_the_text_shows_the_newest_approvals_and_any_that_still_apply(tmp_path):
    body = {"repo": "owner/repo", "number": 7, "head_sha": OLD_HEAD}
    specs = [(f"approval-{n}", "chat-ask", f"pr-status-{n}",
              {"kind": "approval", "prompt": "Close owner/repo#7", "github_identity": {"repo": "owner/repo", "pr_id": PR_ID},
               "platform_status": binding("close", body), "work_key": f"pr-status:{n}", "acquisition": f"c-{n}"})
             for n in range(10)]
    db = make_db(tmp_path / "m.db", review_base=BASE, approvals=specs)
    text, value, _ = run(tmp_path, db=db)
    assert value["approvals"][0]["source"] == "review run run-1"  # the oldest
    text, _, _ = run(tmp_path, db=db, json_out=False)
    shown = [line for line in text.stdout.splitlines() if line.startswith("  - ")]
    assert len(shown) == 9 and "review run run-1" in shown[0] and "applies to the live head" in shown[0]
    assert "(2 older approvals in --json)" in text.stdout


def test_every_check_must_pass_before_a_merge_and_a_cited_message_needs_some(tmp_path):
    db = make_db(tmp_path / "m.db", mode="review", review_base=BASE)
    failing = [check("backend"), check("privacy"), check("lint", conclusion="FAILURE", required=False)]
    _, value, _ = run(tmp_path, pull(checks=failing), db=db)
    assert value["next_step"].startswith("Blocked: a check that is not required failed")
    running = [check("backend"), check("privacy"), check("lint", status="IN_PROGRESS", conclusion=None, required=False)]
    _, value, _ = run(tmp_path, pull(checks=running), db=db)
    assert value["next_step"].startswith("Wait for checks (checks that are not required)")
    _, value, _ = run(tmp_path, pull(checks=[], required=(), rollup=None), db=db)
    assert "approval card" in value["next_step"] and "none registered is not enough" in value["next_step"]
    _, value, _ = run(tmp_path, db=db)
    assert value["next_step"].startswith("Ready:") and "cite a message the owner typed" in value["next_step"]
    others = pull(author={"login": "someone-else"})
    _, value, _ = run(tmp_path, others, db=db)
    assert "covers only the connected account's own pull request" in value["next_step"]


@pytest.mark.parametrize("claim, label, applies", [
    ("held", "approved", True),
    ("completed", "approved, already used", False),
    ("released", "approved, but its chat no longer holds the action", False),
    (None, "approved, but its chat no longer holds the action", False),
])
def test_a_publication_approval_names_any_documented_action_and_reads_used_once_done(tmp_path, claim, label, applies):
    key = f"github:contribution:rec-1:update:{HEAD}"
    spec = {"kind": "approval", "prompt": "Publish", "work_key": key}
    db = make_db(tmp_path / "m.db", review_base=BASE, approvals=[("approval-p", "chat-pub", "publish-rec-1", spec)],
                 claims=[(key, "chat-pub", claim)] if claim else [])
    _, value, _ = run(tmp_path, db=db, ledger_files={"rec-1.json": record()})
    publication = next(entry for entry in value["approvals"] if entry["source"] == "publication approval approval-p")
    assert publication["action"] == "publish this version (update)"
    assert publication["status"] == label and publication["applies_to_live_head"] is applies
    if not applies:
        text, _, _ = run(tmp_path, db=db, json_out=False, ledger_files={"rec-1.json": record()})
        line = next(line for line in text.stdout.splitlines() if "publication approval approval-p" in line)
        assert "for the live head, but not an approval to act on now" in line


def test_a_takeovers_all_clear_is_no_merge_grant_and_the_owner_decides(tmp_path):
    db = make_db(tmp_path / "m.db", mode="review_fix_merge", review_base=BASE)
    _, value, _ = run(tmp_path, db=db)
    grant = value["approvals"][0]
    assert grant["source"] == "review run run-1" and grant["covers_merge"] is False
    assert grant["pins_reviewed_base"] is False and grant["action"] == "propose repairs; the owner merges"
    assert value["review"]["counts"] is True
    step = value["next_step"]
    assert step.startswith("Ready:") and "guarded merge route may merge" not in step
    assert "needs the owner's approval" in step and "cite a message the owner typed" in step
    assert "review run run-1 is a takeover, which never merges" in step


def test_only_the_platforms_merging_modes_merge_on_a_runs_own_all_clear():
    import inspect
    import re
    from app.routes import contribution_reviews as routes
    script = load_script()
    source = inspect.getsource(routes)
    # The one route call that merges on a run's own all-clear, and the run modes its condition names.
    assert source.count("merge_reviewed_target(") == 1
    call = source.index("merge_reviewed_target(")
    condition = source.rindex("if body.state == \"all_clear\" and row.mode", 0, call)
    merging = sorted(re.findall(r'row\.mode == "(\w+)"', source[condition:source.index("\n", condition)]))
    assert merging == sorted(script.MERGING_MODES)
    assert "A takeover never merges" in source
    modes = routes.ReviewPreview.model_fields["mode"].annotation.__args__
    assert set(script.MERGING_MODES) < set(modes) and "review_fix_merge" not in script.MERGING_MODES


def test_a_standing_change_request_blocks_the_review_runs_merge(tmp_path):
    def opinion(login, state, commit=OLD_HEAD, kind="User"):
        return {"state": state, "author": {"login": login, "__typename": kind}, "commit": {"oid": commit}}
    db = make_db(tmp_path / "m.db", mode="review_merge", review_base=BASE)
    # An older commit's request still stands; a bot's or the author's own never counts.
    value_in = pull(opinions=[opinion("alice", "CHANGES_REQUESTED"), opinion("ci-bot", "CHANGES_REQUESTED", kind="Bot"),
                              opinion("owner", "CHANGES_REQUESTED"), opinion("bob", "APPROVED", HEAD)])
    _, value, _ = run(tmp_path, value_in, db=db)
    assert value["changes_requested_by"] == ["alice"]
    assert value["next_step"].startswith("Blocked: alice asked for changes") and "merge is refused" in value["next_step"]
    text, _, _ = run(tmp_path, value_in, db=db, json_out=False)
    assert "changes requested by alice" in text.stdout
    _, value, _ = run(tmp_path, pull(opinions=[opinion("alice", "APPROVED", HEAD)]), db=db)
    assert value["changes_requested_by"] == [] and value["next_step"].startswith("Ready:")
    assert "no other agent's job holds the pull request" in value["next_step"]
    many = pull()
    many["data"]["repository"]["pullRequest"]["latestOpinionatedReviews"]["totalCount"] = 101
    _, value, _ = run(tmp_path, many, db=db)
    assert value["next_step"].startswith("Unknown:") and "standing opinion" in value["next_step"]


def test_change_requests_match_the_pr_machine():
    from app import contribution_pr_facts as facts
    from app import contribution_pr_machine as machine
    script = load_script()
    def node(login, state, commit, kind="User"):
        return {"state": state, "author": {"login": login, "__typename": kind} if login else None,
                "commit": {"oid": commit} if commit else None}
    cases = [
        [], [node("alice", "CHANGES_REQUESTED", HEAD)], [node("alice", "CHANGES_REQUESTED", OLD_HEAD)],
        [node("alice", "CHANGES_REQUESTED", None)], [node(None, "CHANGES_REQUESTED", OLD_HEAD)],
        [node("bot", "CHANGES_REQUESTED", HEAD, "Bot")], [node("Owner", "CHANGES_REQUESTED", HEAD)],
        [node("alice", "APPROVED", HEAD), node("Bob", "CHANGES_REQUESTED", OLD_HEAD), node("carol", "COMMENTED", HEAD)],
        [node("alice", "DISMISSED", HEAD)],
    ]
    for nodes in cases:
        reviews = facts.opinions({"latestOpinionatedReviews": {"nodes": nodes}})
        derived = machine.derive({"head": HEAD, "author": "owner", "reviews": reviews})
        assert script.change_requests(nodes, "owner") == [*derived["changes_at_head"], *derived["changes_older"]], nodes


def test_a_one_tap_key_matches_only_its_own_repository(tmp_path):
    import sqlite3
    script = load_script()
    db = make_db(tmp_path / "m.db", attempts=[(HEAD, "unknown")])
    con = sqlite3.connect(db)
    try:
        # "_" is a LIKE wildcard: owner_repo must not read owner/repo's attempt.
        assert script.merge_attempts(con, ["owner_repo"], 7) == []
        assert [item["head_sha"] for item in script.merge_attempts(con, ["owner/repo"], 7)] == [HEAD]
    finally:
        con.close()


def test_mirrored_constants_match_the_platform():
    from app import contribution_review_runs as reviews
    from app import owner_input_requests
    from app.routes import contribution_reviews as routes
    script = load_script()
    assert script.RUN_STOP_KEY == routes.REVIEW_STOP_KEY
    assert script.OWNER_APPROVERS == tuple(owner_input_requests.OWNER_APPROVERS)
    assert script.MERGE_SETTLEMENTS == tuple(reviews.MERGE_SETTLEMENTS)
    assert script.PRIVATE_REVIEW == reviews.PRIVATE_REVIEW
    # Every hashable chat status action pins exactly the pull request (and, for a merge, a method).
    for action in script.HASHABLE_ACTIONS:
        fields = set(routes.CHAT_STATUS_MODELS[action].model_fields)
        assert fields == ({"repo", "number", "head_sha", "method"} if action == "merge" else {"repo", "number", "head_sha"})
    method = routes.DirectMerge.model_fields["method"].annotation
    assert set(script.MERGE_METHODS) - {None} == set(method.__args__[0].__args__)
    assert script.MERGE_DISPATCH_WINDOW_SECONDS == reviews.MERGE_DISPATCH_WINDOW_SECONDS
    assert script.one_tap_key("Owner/Repo", 7, HEAD) == reviews.merge_work_key(
        {"repo": "Owner/Repo", "number": 7, "head_sha": HEAD})


def test_chat_status_request_fields_match_the_platform():
    """The fields the script reads from a saved chat status approval, as the platform writes them."""
    import inspect
    from app import contribution_direct_merge, contribution_pull_status
    from app.routes import contribution_reviews as routes
    script = load_script()
    ask = inspect.getsource(routes.ask_chat_status_approval)
    assert f'key = "{script.STATUS_KEY_PREFIX}" + binding' in ask
    for line in ('normalized["github_identity"] = sheet["identity"]', 'normalized["platform_status"] = binding',
                 'normalized["acquisition"] = claim["acquisition_id"]', '"work_key": f"pr-status:{binding}"',
                 'work_key=spec["work_key"]'):
        assert line in ask, line
    # Both identities a status card pins carry the pull request's node id.
    assert "pr_id" in contribution_pull_status.status_identity({"repo": "r", "pr_id": PR_ID, "actor_id": 1})
    assert '"pr_id": target["pr_id"]' in inspect.getsource(contribution_direct_merge.merge_identity)


MIRROR_ITEMS = [
    {}, {"state": "merging"}, {"state": "merge_unknown"}, {"state": "queued"}, {"state": "merged"},
    {"state": "all_clear"}, {"state": "needs_you", "merge_attempted": True},
    {"state": "merge_unknown", "pr_merged": {"head_sha": HEAD}}, {"merge_attempted": True, "head_moved": {}},
    {"state": "queued", "pr_closed_unmerged": {"attempted_head_sha": HEAD}},
]


def test_merge_attempt_rules_match_the_platform():
    from app import contribution_review_runs as reviews
    script = load_script()
    for entry in MIRROR_ITEMS:
        assert script.merge_attempted(entry) == reviews.merge_attempted(entry), entry
        assert script.merge_settled(entry) == reviews.merge_settled(entry), entry


def test_public_merge_blocker_matches_the_platform():
    from types import SimpleNamespace
    from app import contribution_review_runs as reviews
    script = load_script()
    options = [None, {}, {"post_review": True}, {"post_review": True, "propose_verdict": True}]
    items = [{}, {"public_review": {"state": "posted"}}, {"public_review": {"state": "unknown"}},
             *({"verdict_proposal": {"event": event, "state": state, "dismissed_on_github": dismissed}}
               for event in ("APPROVE", "COMMENT", "REQUEST_CHANGES")
               for state in ("proposed", "posted", "discarded", "unknown") for dismissed in (False, True))]
    for mode in ("review", "review_merge", "review_fix_merge"):
        for frozen in options:
            for entry in items:
                platform = reviews.public_merge_blocker(SimpleNamespace(mode=mode, options_json=frozen), entry)
                assert (script.public_merge_blocker(mode, frozen or {}, entry) is None) == (platform is None), (mode, frozen, entry)


def test_the_accepted_receipt_matches_the_platforms_all_clear_receipt():
    from fastapi import HTTPException
    from app.routes.contribution_reviews import _all_clear_receipt
    script = load_script()
    base = item(HEAD, BASE)
    private = item(HEAD, BASE)
    private["independent_reviews"][0]["purpose"] = "private_review"
    superseded = item(HEAD, BASE)
    superseded["independent_reviews"].append(receipt(HEAD, OLD_BASE, "needs_you", rid="receipt-2"))
    other_reviewer = item(HEAD, BASE)
    other_reviewer["independent_reviews"].append(receipt(HEAD, BASE, "needs_you", rid="receipt-2", delegation="reviewer-2"))
    untested = item(HEAD, BASE)
    untested["independent_reviews"][0]["tests_passed"] = False
    cases = [base, private, superseded, other_reviewer, untested, {**base, "state": "needs_you"},
             {**base, "head_sha": OLD_HEAD}, {**base, "independent_receipt_id": "missing"},
             {**base, "independent_receipt_id": None}, item(HEAD, BASE, "needs_you")]
    for entry in cases:
        mine = script.accepted_receipt(entry)
        target = {"head_sha": HEAD, "base_sha": BASE}
        try:
            platform = _all_clear_receipt(entry, target)
        except HTTPException:
            platform = None
        expected = mine if mine and mine["head_sha"] == HEAD and mine["base_sha"] == BASE else None
        assert platform is expected, entry
