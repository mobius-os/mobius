"""Hermetic contract tests for the PR decision snapshot (no network, auth or live database)."""

import hashlib
import importlib.util
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess

import pytest

# Platform fixtures: review runs, verdicts, takeovers and chat status cards driven through the real routes.
from tests.test_chat_pull_status_approval import apply as apply_status, ask as ask_status, intent as status_intent
from tests.test_chat_pull_status_approval import owner_answer, status_harness  # noqa: F401  (fixture)
from tests.test_contribution_review_runs import BASE as RUN_BASE, CHECKS, ITEM as RUN_ITEM, report, setup  # noqa: F401
from tests.test_contribution_review_verdicts import _decide, _grant, _record, _resumes

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
HEAD = "a" * 40
OLD_HEAD = "b" * 40
BASE = "c" * 40
OLD_BASE = "d" * 40
MERGE = "e" * 40
NEW_HEAD = "f" * 40
PR_ID = "PR_test_node_7"


def load_script():
    spec = importlib.util.spec_from_file_location("pr_snapshot", SCRIPTS / "pr-snapshot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(name, status="COMPLETED", conclusion="SUCCESS", required=True):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion, "isRequired": required}


def opinion(login, state, commit=OLD_HEAD, kind="User"):
    return {"state": state, "author": {"login": login, "__typename": kind}, "commit": {"oid": commit}}


# A writer other than the author approved the live head: the review run's merge needs it (not_ready_to_merge).
APPROVED_HERE = (opinion("sam", "APPROVED", HEAD),)


def pull(state="OPEN", *, head=HEAD, draft=False, mergeable="MERGEABLE", merge_state="CLEAN", checks=None,
         required=("backend", "privacy"), queue_entry=None, removals=(), review_decision=None, rules=(None,),
         rollup="derived", opinions=APPROVED_HERE, queue_enabled=False, name="Owner/Repo", base=BASE,
         pr_id=PR_ID, **extra):
    nodes = [check("backend"), check("privacy"), check("lint", required=False)] if checks is None else checks
    if rollup == "derived":  # GitHub's overall state across every check, as the fixture's checks imply
        runs = [node for node in nodes if node["__typename"] == "CheckRun"]
        rollup = ("FAILURE" if any(node["conclusion"] in ("FAILURE", "CANCELLED") for node in runs)
                  else "PENDING" if any(node["status"] != "COMPLETED" for node in runs) else "SUCCESS")
    return {"data": {"viewer": {"login": "owner"}, "repository": {
        "nameWithOwner": name,
        "pullRequest": {
            "id": pr_id, "number": 7, "title": "Fix a thing", "url": "https://github.com/owner/repo/pull/7",
            "state": state, "isDraft": draft, "author": {"login": "owner"},
            "headRefName": "fix/thing", "headRefOid": head, "baseRefName": "main",
            "mergeable": mergeable, "mergeStateStatus": merge_state, "reviewDecision": review_decision,
            "isMergeQueueEnabled": queue_enabled,
            "latestOpinionatedReviews": {"totalCount": len(opinions), "nodes": list(opinions)},
            "mergeCommit": {"oid": MERGE} if state == "MERGED" else None,
            "mergedAt": None, "closedAt": None,
            "isInMergeQueue": queue_entry is not None, "mergeQueueEntry": queue_entry,
            "autoMergeRequest": None,
            "baseRef": {"target": {"oid": base}, "rules": {"totalCount": len(rules), "nodes": [
                            {"parameters": {"requiredStatusChecks": [{"context": name}]}} if name else {"parameters": {}}
                            for name in rules]},
                        "refUpdateRule": None if required is None else {"requiredStatusCheckContexts": list(required)}},
            "timelineItems": {"nodes": [{"__typename": "RemovedFromMergeQueueEvent", "createdAt": at, "reason": reason}
                                        for at, reason in removals]},
            "commits": {"nodes": [{"commit": {"oid": head, "statusCheckRollup": None if rollup is None else {
                "state": rollup, "contexts": {"totalCount": len(nodes), "nodes": nodes}}}}]},
            **extra,
        }}}}


def compare_on(base):
    return {"data": {"repository": {"ref": {"target": {"oid": base}, "compare": {"behindBy": 3, "aheadBy": 1}}}}}


COMPARE = compare_on(BASE)


def binding(action, body):
    canonical = json.dumps({"v": 1, "action": action, "body": body}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def receipt(head, base, state="all_clear", *, rid="receipt-1", delegation="reviewer-1", tests_passed=True, **extra):
    return {"id": rid, "head_sha": head, "base_sha": base, "state": state, "tests_passed": tests_passed,
            "delegation_id": delegation, **extra}


def item(head, base, state="all_clear", *, accepted=True, **extra):
    """A review-run item with one independent receipt for its head and base.

    Only a takeover saves the receipt it accepted (`accepted`); review and
    review_merge results never name one (report_outcome).
    """
    first = receipt(head, base, state)
    return {"state": state, "head_sha": head, "reviewed_base_sha": base, "tests_passed": True,
            "independent_reviews": [first], **({"independent_receipt_id": first["id"]} if accepted else {}), **extra}


def make_db(path, *, review_head=HEAD, verdict="all_clear", grant_head=None, merge_approval_head=None,
            approval_status="answered", attempts=(), mode="review_fix_merge", stopped=False, claim="held",
            replaced=False, answered_by="owner", review_base=OLD_BASE, repo="owner/repo", outcome=None,
            options=None, runs=(), approvals=(), claims=(), chat_started=True):
    """A database with the platform's own schema (app.models), holding just the rows a test names.

    `runs` adds later runs as (mode, item, head) or (mode, item, head, base).
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app import models

    engine = create_engine(f"sqlite:///{path}")
    models.Base.metadata.create_all(engine)
    with Session(engine) as db:
        def add_run(run_id, run_mode, outcome_value, at, *, head=None, base=None, stop=False, run_options=None):
            target = {"repo": repo, "number": 7, "head_sha": head, "base_ref": "main", "base_sha": base or review_base,
                      **({"approval": {"source": "chat", "chat_id": "chat-run"}} if chat_started else {})}
            db.add(models.ContributionReviewRun(
                id=run_id, owner_id=1, request_id=run_id, mode=run_mode, github_actor_id="1",
                options_json=run_options, targets_json=[target], chat_id="chat-run", created_at=at,
                outcomes_json={f"{repo}#7": outcome_value, **({"_review_stop": {"state": "requested"}} if stop else {})}))

        if review_head:
            made = item(review_head, review_base, verdict, accepted=mode == "review_fix_merge")
            add_run("run-1", mode, outcome if outcome is not None else made,
                    datetime(2026, 12, 20, 10), head=grant_head or review_head, stop=stopped, run_options=options)
        for index, (run_mode, outcome_value, head, *base) in enumerate(runs, start=2):
            add_run(f"run-{index}", run_mode, outcome_value, datetime(2026, 12, 20, 10 + index), head=head,
                    base=base[0] if base else None)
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
        for row_id, chat_id, key, spec, *status in approvals:
            answered = not status or status[0] == "answered"
            db.add(models.OwnerInputRequest(
                id=row_id, chat_id=chat_id, key=key, status=status[0] if status else "answered", spec_json=spec,
                revision=1, answer_json={"selected": ["0"]} if answered else None,
                answered_by="owner" if answered else None, answered_revision=1 if answered else None,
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


def ready_card(head, status="answered", row_id="approval-r"):
    body = {"repo": "owner/repo", "number": 7, "head_sha": head}
    spec = {"kind": "approval", "prompt": "Open for review: owner/repo#7",
            "github_identity": {"repo": "owner/repo", "pr_id": PR_ID}, "platform_status": binding("ready", body),
            "work_key": f"pr-status:{row_id}", "acquisition": f"acq-{row_id}"}
    return (row_id, "chat-ask", f"pr-status-{row_id}", spec, status)


def test_draft_is_blocked_on_marking_ready_in_the_words_its_approval_allows(tmp_path):
    process, value, _ = run(tmp_path, pull(draft=True, merge_state="DRAFT"))
    assert value["state"] == "draft" and "it is a draft, and marking it ready needs approval" in value["next_step"]
    # An approved ready card for the live head, whose chat still holds the claim.
    from app import models
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    db = make_db(tmp_path / "ready.db", review_base=BASE, approvals=[ready_card(HEAD)])
    engine = create_engine(f"sqlite:///{db}")
    with Session(engine) as session:
        session.add(models.AgentWorkClaim(id="c-r", acquisition_id="acq-approval-r", owner_id=1,
                                          work_key="pr-status:approval-r", summary="ready", owner_chat_id="chat-ask",
                                          owner_run_id="run-ask"))
        session.commit()
    engine.dispose()
    _, value, _ = run(tmp_path, pull(draft=True, merge_state="DRAFT"), db=db)
    card = next(entry for entry in value["approvals"] if entry["source"] == "chat approval approval-r")
    assert card["status_action"] == "ready" and card["applies_to_live_head"] is True
    assert ("it is a draft, and chat approval approval-r approves marking ready head " + HEAD[:12]) in value["next_step"]
    assert "only its own chat (chat-ask)" in value["next_step"]
    # Waiting for the owner on this head: never ask again.
    db = make_db(tmp_path / "open.db", review_base=BASE, approvals=[ready_card(HEAD, "open")])
    _, value, _ = run(tmp_path, pull(draft=True, merge_state="DRAFT"), db=db)
    assert "marking ready head " + HEAD[:12] + " waits on chat approval approval-r" in value["next_step"]
    assert "do not ask again" in value["next_step"]
    # One for an older head is needed afresh.
    db = make_db(tmp_path / "old.db", review_base=BASE, approvals=[ready_card(OLD_HEAD, "open")])
    _, value, _ = run(tmp_path, pull(draft=True, merge_state="DRAFT"), db=db)
    assert "marking it ready needs approval" in value["next_step"]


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
    assert "review run run-1 (the owner's approval in its chat) covers this head on its pinned base, and only its own chat (chat-run) can use it" in value["next_step"]
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "stopped.db", mode="review_merge", review_base=BASE, stopped=True))
    assert [item["applies_to_live_head"] for item in value["approvals"]] == [False]
    assert "needs the owner's approval" in value["next_step"]


def test_a_moved_base_blocks_a_run_that_pins_it_and_is_named_for_a_chat_approval(tmp_path):
    _, value, _ = run(tmp_path, db=make_db(tmp_path / "run.db", mode="review_merge"))
    assert value["next_step"].startswith("Blocked: review run run-1 pinned base " + OLD_BASE[:12])
    assert "merges only on its pinned base" in value["next_step"]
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
        # A takeover accepts the receipt it reports all clear on (require_independent_clear).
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
                 options={"post_review": True, "propose_verdict": True}, outcome=item(HEAD, BASE, accepted=False, verdict_proposal=proposal))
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


def test_a_run_merges_only_on_its_own_all_clear(tmp_path):
    # run-1 reviewed the head but may not merge; run-2 may merge but has not reported its own review.
    db = make_db(tmp_path / "m.db", mode="review", review_base=BASE,
                 runs=[("review_merge", {"state": "reviewing", "head_sha": HEAD}, HEAD, BASE)])
    _, value, _ = run(tmp_path, db=db)
    assert value["review"]["source"] == "review run run-1" and value["review"]["counts"] is True
    second = next(entry for entry in value["approvals"] if entry["source"] == "review run run-2")
    assert second["applies_to_live_head"] is False and "has not reported its own review" in second["status"]
    assert "guarded merge route may merge" not in value["next_step"]
    assert "review run run-2 cannot merge it: it has not reported its own review" in value["next_step"]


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


def test_a_standing_change_request_blocks_the_review_runs_merge(tmp_path):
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


def test_opinion_standing_matches_the_pr_machine():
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
        [node("alice", "DISMISSED", HEAD)], [node("alice", "APPROVED", OLD_HEAD), node("bob", "APPROVED", None)],
        [node("Owner", "APPROVED", HEAD), node("bot", "APPROVED", HEAD, "Bot")],
    ]
    for nodes in cases:
        reviews = facts.opinions({"latestOpinionatedReviews": {"nodes": nodes}})
        derived = machine.derive({"head": HEAD, "author": "owner", "reviews": reviews})
        mine = script.opinion_standing(nodes, "owner", HEAD)
        assert mine["changes"] == [*derived["changes_at_head"], *derived["changes_older"]], nodes
        assert mine["approved_at_head"] == derived["approved_at_head"], nodes
        assert mine["approved_older"] == derived["approved_older"], nodes
        # not_ready_to_merge's approval rule, on facts without a carried approval.
        refusal = machine._approval_reason(derived)
        assert (refusal == "") is bool(mine["approved_at_head"]), nodes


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
    assert set(script.HASHABLE_ACTIONS) | set(script.RUN_ACTIONS) < set(routes.CHAT_STATUS_MODELS)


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


# ---------------------------------------------------------------- parity with the platform's own behaviour

def in_process(monkeypatch, value, compare=None):
    """The script loaded here, reading this pull request from a fixture and the platform's test database."""
    script = load_script()
    compare = compare or compare_on(value["data"]["repository"]["pullRequest"]["baseRef"]["target"]["oid"])
    monkeypatch.setattr(script, "graphql", lambda query, **_: (compare if "compare(" in query else value)["data"])
    return script


def platform_pull(**changes):
    """The platform review-run fixture's pull request, as the snapshot's GraphQL read sees it."""
    return pull(**{"name": RUN_ITEM["repo"], "head": RUN_ITEM["head_sha"], "base": RUN_BASE, "pr_id": "PR_7",
                   "opinions": (opinion("sam", "APPROVED", RUN_ITEM["head_sha"]),), **changes})


def platform_snapshot(monkeypatch, tmp_path, **changes):
    script = in_process(monkeypatch, platform_pull(**changes))
    return script.snapshot(RUN_ITEM["repo"], RUN_ITEM["number"], ledger_dir=tmp_path)


@pytest.mark.parametrize("mode", ["review", "review_merge"])
def test_only_the_merging_modes_merge_on_their_own_all_clear(setup, monkeypatch, mode):
    """The platform's report route merges a run's own all-clear only in MERGING_MODES (no receipt needed)."""
    from app import contribution_review_runs as domain
    db, row, _ = setup
    row.mode = mode
    db.commit()
    merged = []
    monkeypatch.setattr(domain, "perform_merge", lambda *a: merged.append(1) or {"merged": True, "sha": "landed"})
    report(setup)
    assert bool(merged) is (mode in load_script().MERGING_MODES)


def test_an_app_started_review_merge_run_waiting_on_the_owners_submit_then_merging(setup, monkeypatch, tmp_path):
    """review_merge per the platform: the owner's Approve, once posted, is all the run waits for."""
    db, row = _grant(setup, propose_verdict=True)
    events = []
    _record(monkeypatch, events)
    _resumes(monkeypatch)
    proposal = report(setup, publish=True)["run"]["items"][0]["verdict_proposal"]
    db.refresh(row)
    assert "independent_receipt_id" not in json.dumps(row.targets_json) and not row.outcomes_json[
        f"{RUN_ITEM['repo']}#7"].get("independent_receipt_id")
    value = platform_snapshot(monkeypatch, tmp_path)
    grant = value["approvals"][0]
    # Started from Contribute, with no chat approval on its target: the owner's selection grants just the same.
    assert grant["granted_by"] == "the owner's selection in Contribute" and grant["waiting"]
    assert value["next_step"].startswith("Blocked: review run batch merges head " + RUN_ITEM["head_sha"][:12])
    assert "submit it in Contribute" in value["next_step"] and "do not ask again" in value["next_step"]
    assert "has not accepted" not in value["next_step"]
    _decide(setup, "submit", proposal["id"])  # posted; the run is resumed to re-send its all-clear
    value = platform_snapshot(monkeypatch, tmp_path)
    assert value["approvals"][0]["applies_to_live_head"] is True
    assert value["next_step"].startswith("Ready:") and "review run batch's own all-clear" in value["next_step"]
    assert "guarded merge route may merge" in value["next_step"]
    # The platform then merges in exactly that state.
    assert report(setup, publish=True)["run"]["items"][0]["state"] == "merged"
    assert [event[0] for event in events] == ["post", "merge"]


def test_a_review_merge_run_on_a_moved_base_is_blocked_as_the_platform_refuses(setup, monkeypatch, tmp_path):
    _grant(setup, propose_verdict=True)
    _record(monkeypatch, [])
    _resumes(monkeypatch)
    proposal = report(setup, publish=True)["run"]["items"][0]["verdict_proposal"]
    _decide(setup, "submit", proposal["id"])
    value = platform_snapshot(monkeypatch, tmp_path, base=NEW_HEAD)
    assert value["next_step"].startswith("Blocked: review run batch pinned base " + RUN_BASE[:12])


def test_a_refused_review_merge_shows_the_saved_refusal(setup, monkeypatch, tmp_path):
    """merge_reviewed_target saves a refused merge as needs_you, its summary the refusal."""
    from app import contribution_review_runs as domain
    monkeypatch.setattr(domain, "pull_checks", lambda *a: {**CHECKS, "latestOpinionatedReviews": {"nodes": []}})
    monkeypatch.setattr(domain, "perform_merge", lambda *a: pytest.fail("merged"))
    assert report(setup)["run"]["items"][0]["state"] == "needs_you"
    value = platform_snapshot(monkeypatch, tmp_path)
    status = value["approvals"][0]["status"]
    assert "saved as needs_you (Nobody has approved it yet.)" in status
    assert "review run batch cannot merge it: its result for head" in value["next_step"]
    assert "Nobody has approved it yet." in value["next_step"] and "has not accepted" not in value["next_step"]


def test_a_private_review_shows_its_own_result_and_child_receipts(setup, monkeypatch, tmp_path):
    """A private review saves no accepted receipt id (report_outcome), so its own result stands beside the receipt."""
    from app import contribution_review_runs as domain
    db, row, _ = setup
    row.mode = "review"
    db.commit()
    key = domain.key(RUN_ITEM)
    child = {"id": "child-1", "delegation_id": "reviewer-1", "head_sha": RUN_ITEM["head_sha"], "base_sha": RUN_BASE,
             "state": "all_clear", "tests_passed": True}
    domain.save_outcome(db, row, key, {"state": "reviewing", "independent_reviews": [child]})
    report(setup, state="needs_you", summary="One bug in the parser")
    db.refresh(row)
    assert "independent_receipt_id" not in row.outcomes_json[key]
    value = platform_snapshot(monkeypatch, tmp_path)
    assert value["review"]["source"] == "review run batch" and value["review"]["counts"] is False
    assert "review run batch saved its own result for this head as needs_you (One bug in the parser)" in value["next_step"]
    assert "has not accepted" not in value["next_step"]
    report(setup)  # the same run's own all-clear, saved privately
    value = platform_snapshot(monkeypatch, tmp_path)
    assert value["review"]["counts"] is True and value["review"]["run_item_state"] == "all_clear"
    assert value["next_step"].startswith("Ready:") and "guarded merge route may merge" not in value["next_step"]


def test_a_takeovers_accepted_receipt_from_the_platform_counts_and_never_merges(setup, monkeypatch, tmp_path):
    import asyncio
    from app import contribution_review_runs as domain
    from app.routes import contribution_reviews as routes
    from tests.test_contribution_review_workflows import reviewer_context
    db, row, _, _, reviewer, body = reviewer_context(setup, monkeypatch)
    receipt_id = asyncio.run(routes.independent_review(1, row.id, body, db, reviewer))["independent_receipt_id"]
    monkeypatch.setattr(domain, "perform_merge", lambda *a: pytest.fail("a takeover merged"))
    report(setup, tests_passed=True, reviewed_base_sha=RUN_BASE, independent_receipt_id=receipt_id)
    value = platform_snapshot(monkeypatch, tmp_path)
    assert value["review"]["counts"] is True and value["review"]["run_mode"] == "review_fix_merge"
    grant = value["approvals"][0]
    assert grant["covers_merge"] is False and grant["action"] == "propose repairs; the owner merges"
    step = value["next_step"]
    assert step.startswith("Ready:") and "guarded merge route may merge" not in step
    assert "review run batch is a takeover, which never merges" in step


def test_effective_target_matches_the_platform():
    from types import SimpleNamespace
    from app import contribution_review_runs as domain
    script = load_script()
    original = {"repo": "owner/repo", "number": 7, "head_sha": HEAD, "base_sha": BASE}
    pushed = {"id": "r1", "from_sha": HEAD, "head_sha": NEW_HEAD, "base_sha": OLD_BASE, "state": "pushed"}
    items = [{}, {"successor": {"head_sha": NEW_HEAD, "base_sha": OLD_BASE}, "repair_attempts": [pushed]},
             {"base_advance": {"head_sha": HEAD, "from_base_sha": BASE, "base_sha": OLD_BASE}},
             {"base_advance": {"head_sha": OLD_HEAD, "from_base_sha": BASE, "base_sha": OLD_BASE}}]
    for mode in ("review", "review_merge", "review_fix_merge"):
        for entry in items:
            row = SimpleNamespace(mode=mode, outcomes_json={"owner/repo#7": entry})
            platform = domain.effective_target(row, original)
            assert script.effective_target(mode, original, entry) == (platform["head_sha"], platform["base_sha"])


def run_waiting_to_merge(head, base):
    """A review_merge item whose owner-posted approval waits for its merge (approved_merge_waiting)."""
    return {"state": "all_clear", "head_sha": head, "reviewed_base_sha": base,
            "verdict_proposal": {"event": "APPROVE", "state": "posted"}}


def test_the_base_check_uses_the_merging_runs_own_pinned_base(tmp_path):
    from types import SimpleNamespace
    from app import contribution_review_runs as domain
    verdicts = {"post_review": True, "propose_verdict": True}
    assert domain.approved_merge_waiting(SimpleNamespace(mode="review_merge"), run_waiting_to_merge(HEAD, BASE))
    # run-1 waits to merge on the old base; run-2's receipt of the same head is on the live base.
    db = make_db(tmp_path / "old.db", mode="review_merge", review_base=OLD_BASE, options=verdicts,
                 outcome=run_waiting_to_merge(HEAD, OLD_BASE),
                 runs=[("review", item(HEAD, BASE, accepted=False), HEAD, BASE)])
    _, value, _ = run(tmp_path, db=db)
    assert value["review"]["source"] == "review run run-2" and value["review"]["base_moved_since"] is False
    assert value["next_step"].startswith("Blocked:") and "review run run-1 pinned base " + OLD_BASE[:12] in value["next_step"]
    assert "guarded merge route may merge" not in value["next_step"]
    # The reverse: the merging run pinned the live base, and another run's receipt names an older one.
    db = make_db(tmp_path / "live.db", mode="review_merge", review_base=BASE, options=verdicts,
                 outcome=run_waiting_to_merge(HEAD, BASE),
                 runs=[("review", item(HEAD, OLD_BASE, accepted=False), HEAD, OLD_BASE)])
    _, value, _ = run(tmp_path, db=db)
    assert value["review"]["base_moved_since"] is True
    assert value["next_step"].startswith("Ready:") and "review run run-1's own all-clear" in value["next_step"]
    assert "its base moved" not in value["next_step"]


def test_an_app_started_run_grants_like_a_chat_approved_one(tmp_path):
    db = make_db(tmp_path / "m.db", mode="review_merge", review_base=BASE, chat_started=False)
    _, value, _ = run(tmp_path, db=db)
    assert value["approvals"][0]["applies_to_live_head"] is True
    assert "review run run-1 (the owner's selection in Contribute) covers this head" in value["next_step"]


def test_the_review_runs_merge_needs_a_writers_approval_of_this_head(tmp_path):
    db = make_db(tmp_path / "m.db", mode="review_merge", review_base=BASE)
    _, value, _ = run(tmp_path, pull(opinions=()), db=db)
    assert value["next_step"].startswith("Blocked: the review run's merge needs a writer's approval of this head")
    assert "nobody has approved it yet" in value["next_step"]
    _, value, _ = run(tmp_path, pull(opinions=(opinion("sam", "APPROVED", OLD_HEAD),)), db=db)
    assert "sam approved only an older version" in value["next_step"]
    # A chat merge card asks no such approval (merge_exact_pull): the owner merges with it.
    _, value, _ = run(tmp_path, pull(opinions=()), db=make_db(tmp_path / "card.db", merge_approval_head=HEAD,
                                                             review_base=BASE))
    assert value["next_step"].startswith("Ready:")


def test_merge_gate_matches_the_platforms_merge_blocker():
    from app import contribution_review_runs as domain
    script = load_script()
    target = {"head_sha": HEAD}
    repo = {"permissions": {"push": True}}
    open_pull = {"state": "open", "draft": False}
    states = ["CLEAN", "BEHIND", "BLOCKED", "UNSTABLE", "HAS_HOOKS", "DIRTY", "DRAFT", "UNKNOWN"]
    for mergeable in ("MERGEABLE", "CONFLICTING", "UNKNOWN"):
        for merge_state in states:
            for queue in (True, False, None):
                for decision in (None, "APPROVED", "REVIEW_REQUIRED", "CHANGES_REQUESTED"):
                    for rollup in (None, "SUCCESS", "PENDING", "FAILURE"):
                        pr = {"headRefOid": HEAD, "mergeable": mergeable, "mergeStateStatus": merge_state,
                              "isMergeQueueEnabled": queue, "reviewDecision": decision,
                              "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup and {"state": rollup}}}]}}
                        platform = domain.merge_blocker(target, repo, open_pull, pr)
                        mine = script.merge_gate(mergeable, merge_state, queue, decision, rollup)
                        assert (mine is None) == (platform is None), pr


@pytest.mark.parametrize("merge_state, queue, starts", [
    ("HAS_HOOKS", False, "Blocked: GitHub reports merge state has_hooks"),
    ("BEHIND", False, "Blocked: it is 3 commit(s) behind its base and no merge queue serves it"),
    ("BEHIND", True, "Ready:"),
    ("UNSTABLE", False, "Blocked: GitHub reports merge state unstable"),
    ("UNKNOWN", False, "Unknown: GitHub has not finished computing mergeability"),
    ("CLEAN", None, "Unknown: GitHub did not say whether a merge queue serves this pull request"),
])
def test_merge_states_follow_the_guarded_routes_allowlist(tmp_path, merge_state, queue, starts):
    db = make_db(tmp_path / "m.db", mode="review", review_base=BASE)
    _, value, _ = run(tmp_path, pull(merge_state=merge_state, queue_enabled=queue), db=db)
    assert value["next_step"].startswith(starts), value["next_step"]
    # Neither a required review GitHub still asks for.
    _, value, _ = run(tmp_path, pull(review_decision="REVIEW_REQUIRED", merge_state="BLOCKED"), db=db)
    assert "GitHub's review decision is review_required" in value["next_step"]


def test_an_unopenable_database_is_a_read_failure_with_the_snapshot_printed(monkeypatch, tmp_path):
    import sqlite3
    path = make_db(tmp_path / "m.db")
    script = in_process(monkeypatch, pull())
    def refuse(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(script.sqlite3, "connect", refuse)
    value = script.snapshot("owner/repo", 7, db=str(path), ledger_dir=tmp_path)
    assert value["read_failures"] == ["Möbius records: the Möbius review and approval records could not be read"]
    assert value["next_step"].startswith("Unknown: Möbius records")


def test_every_database_read_shares_one_read_transaction(tmp_path):
    script = load_script()
    con = script.connect_read_only(make_db(tmp_path / "m.db"))
    try:
        assert con.in_transaction
        con.execute("SELECT count(*) FROM contribution_review_runs").fetchone()
        assert con.in_transaction
    finally:
        con.close()


def repair_spec(run_id, *, attempt_id=None, head=HEAD, prompt_pr="owner/repo#7", row="approval-x"):
    identity = {"run_id": run_id, "actor_id": "1", **({"attempt_id": attempt_id, "head_sha": NEW_HEAD,
                                                        "diff_sha256": "d" * 64} if attempt_id else {})}
    body = {"repo": "owner/repo", "number": 7, "head_sha": head, "run_id": run_id,
            **({"attempt_id": attempt_id} if attempt_id else {"request_id": "req-12345678"})}
    prompt = (f"Push the proposed repair to {prompt_pr}" if attempt_id
              else f"Let the repair of {prompt_pr} also change these test files")
    return {"kind": "approval", "prompt": prompt, "github_identity": identity,
            "platform_status": binding("repair-push" if attempt_id else "repair-scope", body),
            "work_key": f"pr-status:{row}", "acquisition": f"acq-{row}"}


def test_repair_cards_are_matched_through_the_runs_holding_this_pull_request(tmp_path):
    attempt = {"id": "attempt-1", "from_sha": HEAD, "head_sha": NEW_HEAD, "state": "proposed"}
    outcome = {**item(HEAD, BASE), "state": "needs_you", "repair_attempts": [attempt]}
    approvals = [("approval-p", "chat-run", "pr-status-p", repair_spec("run-1", attempt_id="attempt-1", row="approval-p")),
                 ("approval-s", "chat-run", "pr-status-s", repair_spec("run-1", row="approval-s"), "open"),
                 # The same run's card for another pull request it holds.
                 ("approval-o", "chat-run", "pr-status-o", repair_spec("run-1", prompt_pr="owner/repo#8", row="approval-o")),
                 # Another run's card.
                 ("approval-z", "chat-run", "pr-status-z", repair_spec("run-9", attempt_id="attempt-1", row="approval-z"))]
    db = make_db(tmp_path / "m.db", review_base=BASE, outcome=outcome, approvals=approvals,
                 claims=[("pr-status:approval-p", "chat-run", "held")])
    # The apply route asks for the exact acquisition the card was asked under.
    import sqlite3
    con = sqlite3.connect(db)
    con.execute("UPDATE agent_work_claims SET acquisition_id = 'acq-approval-p' WHERE work_key = 'pr-status:approval-p'")
    con.commit()
    con.close()
    _, value, _ = run(tmp_path, db=db)
    found = {entry["source"]: entry for entry in value["approvals"] if entry["source"].startswith("chat approval")}
    assert set(found) == {"chat approval approval-p", "chat approval approval-s"}
    push, scope = found["chat approval approval-p"], found["chat approval approval-s"]
    assert push["status_action"] == "repair-push" and push["head_sha"] == HEAD and push["applies_to_live_head"] is True
    assert push["covers_merge"] is False and push["status"] == "approved"
    assert scope["status_action"] == "repair-scope" and scope["head_sha"] is None
    assert scope["status"] == "waiting for the owner" and scope["applies_to_live_head"] is False


def test_approval_cards_keyed_to_this_pull_request_are_read(tmp_path):
    from app import owner_input_requests
    def card(key, row, status="answered"):
        # Stored exactly as the owner_input tool saves an approval card.
        spec = owner_input_requests.normalize_spec({"kind": "approval", "prompt": "Merge owner/repo#7 now?",
                                                    "work_key": key, "options": [{"label": "Merge it"}, {"label": "Not now"}]})
        return (row, "chat-gen", f"merge-{row}", spec, status)
    approvals = [card(f"github:owner/repo:pr:7:{HEAD[:8]}:merge", "gen-1"),
                 card("github:owner/repo:pr:70:merge", "gen-2"), card("github:other/repo:pr:7:merge", "gen-3"),
                 card(f"app-5:github:owner/repo:pr:7:{OLD_HEAD}:review", "gen-4", "open")]
    db = make_db(tmp_path / "m.db", review_base=BASE, approvals=approvals,
                 claims=[(f"github:owner/repo:pr:7:{HEAD[:8]}:merge", "chat-gen", "held")])
    _, value, _ = run(tmp_path, db=db)
    found = {entry["source"]: entry for entry in value["approvals"] if entry["source"].startswith("approval card")}
    assert set(found) == {"approval card gen-1", "approval card gen-4"}
    answered, waiting = found["approval card gen-1"], found["approval card gen-4"]
    assert answered["status"] == 'the owner chose "Merge it"' and answered["head_sha"] == HEAD
    assert answered["covers_merge"] is False and answered["applies_to_live_head"] is None
    assert waiting["status"] == "waiting for the owner" and waiting["head_sha"] == OLD_HEAD
    assert waiting["applies_to_live_head"] is False


def test_work_key_pattern_matches_the_platforms():
    from app import owner_input_requests
    script = load_script()
    assert script.KEY_PULL.pattern == owner_input_requests._KEY_PULL_RE.pattern
    for key in ("github:owner/repo:pr:7:abc:merge", "app-1:github:Owner/Repo:pr:7", "github:owner/repo:pr:70",
                "xgithub:owner/repo:pr:7", "github:contribution:rec:update:" + HEAD):
        links = owner_input_requests.request_links({"work_key": key})
        assert [f"{repo}#{number}" for repo, number in script.KEY_PULL.findall(key)] == [link["label"] for link in links]


def test_with_no_approvals_the_text_names_the_kinds_checked(tmp_path):
    text, _, _ = run(tmp_path, db=make_db(tmp_path / "n.db", review_head=None), json_out=False)
    line = next(line for line in text.stdout.splitlines() if line.startswith("Approvals"))
    assert "none found among the kinds checked:" in line and "none recorded" not in line
    for kind in load_script().APPROVAL_KINDS:
        assert kind in line


def test_status_and_repair_bindings_match_the_platform():
    from app.routes import contribution_reviews as routes
    script = load_script()
    payload = {"repo": "owner/repo", "number": 7, "head_sha": HEAD, "run_id": "run-1", "attempt_id": "attempt-1"}
    intent = routes.ChatStatusIntent(action="repair-push", payload=payload)
    platform = routes._chat_status_binding(intent, routes.CHAT_STATUS_MODELS["repair-push"].model_validate(payload))
    assert script.status_binding("repair-push", payload) == platform
    assert script.match_run_binding(platform, {"run_id": "run-1", "attempt_id": "attempt-1"},
                                    {"repair_attempts": [{"id": "attempt-1", "from_sha": HEAD}]},
                                    ["owner/repo"], 7) == ("repair-push", HEAD)


def test_card_identities_are_what_the_script_matches_on(monkeypatch):
    """Status and merge cards pin the pull request's node id; repair cards pin only their run."""
    from types import SimpleNamespace
    from app import contribution_direct_merge, contribution_pull_status
    from app.routes import contribution_reviews as routes
    assert "pr_id" in contribution_pull_status.status_identity({"repo": "r", "pr_id": PR_ID, "actor_id": 1})
    monkeypatch.setattr(contribution_direct_merge, "_read_object", lambda *a: {"id": 1})
    identity, _ = contribution_direct_merge.merge_identity(None, None, {"repo": "r", "pr_id": PR_ID}, None)
    assert identity["pr_id"] == PR_ID
    row = SimpleNamespace(id="run-1", github_actor_id="1")
    attempt = {"id": "attempt-1", "head_sha": NEW_HEAD, "diff_sha256": "d" * 64}
    for identity in (routes.repair_identity(row, attempt), routes.scope_identity(row)):
        assert identity["run_id"] == "run-1" and "pr_id" not in identity
    assert "attempt_id" in routes.repair_identity(row, attempt) and "attempt_id" not in routes.scope_identity(row)


def test_a_chat_status_cards_standing_matches_what_the_apply_route_does(status_harness):
    """approval_status and claim_held against apply_chat_status_approval, card by card on the platform's own rows."""
    from app import models
    client, _chat, db, auth, calls = status_harness
    script = load_script()
    body = status_intent("ready")
    head, repo, number = body["payload"]["head_sha"], body["payload"]["repo"], body["payload"]["number"]

    def standing(approval_id):
        con = script.connect_read_only(script.database_path(None))
        try:
            found = script.status_approvals(con, "PR_test", [repo], number, head, [], [])
        finally:
            con.close()
        entry = next(entry for entry in found if entry["source"] == f"chat approval {approval_id}")
        assert entry["status_action"] == "ready" and entry["head_sha"] == head
        return entry["applies_to_live_head"]

    def spends(approval_id):
        before = len(calls)
        apply_status(client, auth, approval_id, body)
        return len(calls) > before

    approval_id = ask_status(client, auth, body)
    row = db.get(models.OwnerInputRequest, approval_id)
    assert row.key.startswith(script.STATUS_KEY_PREFIX) and row.spec_json["github_identity"]["pr_id"] == "PR_test"
    assert standing(approval_id) is False and spends(approval_id) is False  # waiting for the owner
    owner_answer(db, approval_id, "1")
    assert standing(approval_id) is False and spends(approval_id) is False  # declined
    db.refresh(row)
    row.status, row.answer_json, row.answered_by, row.answered_revision = "open", None, None, None
    db.commit()
    owner_answer(db, approval_id)
    row.revision += 1  # stale: answered at an older revision
    db.commit()
    assert standing(approval_id) is False and spends(approval_id) is False
    row.answered_revision = row.revision
    claim = db.query(models.AgentWorkClaim).filter_by(work_key=row.spec_json["work_key"]).one()
    claim.released_at = datetime(2026, 12, 21, 12)  # the chat no longer holds the action
    db.commit()
    assert standing(approval_id) is False and spends(approval_id) is False
    claim.released_at = None
    db.commit()
    assert standing(approval_id) is True and spends(approval_id) is True  # the one usable state
    assert standing(approval_id) is False and spends(approval_id) is False  # spent once
