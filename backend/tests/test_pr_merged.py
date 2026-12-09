"""Hermetic contract tests for the merge-wait command (no network or auth)."""

import json
import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pr-merged.sh"
HEAD = "a" * 40
MERGE = "c" * 40


def reply(state="OPEN", *, head=HEAD, merge=MERGE, queued=False, auto_merge=False, **extra):
    return {"data": {"repository": {"pullRequest": {
        "state": state, "headRefOid": head,
        "mergeCommit": {"oid": merge} if state == "MERGED" and merge else None,
        "isInMergeQueue": queued,
        "autoMergeRequest": {"enabledAt": "2026-01-01T00:00:00Z"} if auto_merge else None,
        **extra,
    }}}}


def run(tmp_path, value, *, sha=None, queued=False):
    fixture = tmp_path / "reply.json"
    fixture.write_text(value if isinstance(value, str) else json.dumps(value))
    gh = tmp_path / "gh"
    gh.write_text("""#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
assert args[:2] == ['api', 'graphql'] and 'number=7' in args, args
query = next(a for a in args if a.startswith('query='))[len('query='):].strip()
assert query.startswith('query(') and 'mutation' not in query, query
assert 'timelineItems' not in query and ' merged ' not in query, query
text = open(os.environ['GH_FIXTURE']).read()
if text == 'FAIL':
    print('secret auth diagnostic', file=sys.stderr)
    sys.exit(1)
print(text)
""")
    gh.chmod(0o755)
    env = {**os.environ, "GH_FIXTURE": str(fixture), "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    command = [str(SCRIPT), *(["--queued"] if queued else []), "owner/repo", "7", *([sha] if sha else [])]
    return subprocess.run(command, text=True, capture_output=True, env=env, timeout=10)


def test_merged_pull_request_meets_the_wait(tmp_path):
    process = run(tmp_path, reply("MERGED"))
    assert process.returncode == 0 and process.stderr == ""
    assert process.stdout.strip() == f"Merged as {MERGE[:12]} from head {HEAD[:12]}."


def test_merge_queue_merge_meets_a_queued_wait(tmp_path):
    process = run(tmp_path, reply("MERGED"), queued=True)
    assert process.returncode == 0 and process.stderr == ""


def test_merge_without_a_readable_merge_commit_omits_it(tmp_path):
    process = run(tmp_path, reply("MERGED", merge=None))
    assert process.returncode == 0 and process.stdout.strip() == f"Merged from head {HEAD[:12]}."


def test_open_and_queued_pull_request_is_silent_pending(tmp_path):
    for value in (reply(), reply(queued=True), reply(auto_merge=True)):
        process = run(tmp_path, value)
        assert (process.returncode, process.stdout, process.stderr) == (1, "", "")
    process = run(tmp_path, reply(queued=True), queued=True)
    assert (process.returncode, process.stdout, process.stderr) == (1, "", "")
    process = run(tmp_path, reply(auto_merge=True), queued=True)
    assert process.returncode == 1


def test_closed_unmerged_is_terminal_failure_not_pending(tmp_path):
    process = run(tmp_path, reply("CLOSED"))
    assert process.returncode == 2 and "closed without merging" in process.stderr


def test_dequeued_pull_request_fails_a_queued_wait(tmp_path):
    process = run(tmp_path, reply(), queued=True)
    assert process.returncode == 2 and process.stdout == ""
    assert "not in the merge queue" in process.stderr


def test_stale_history_and_redundant_fields_do_not_drive_the_result(tmp_path):
    # Evidence from an earlier admission (an old queue removal) or a contradictory
    # legacy boolean is neither queried nor rendered; only current state counts.
    stale = {"merged": True, "timelineItems": {"nodes": [{"reason": "stale failed checks"}]}}
    dequeued = run(tmp_path, reply(**stale), queued=True)
    assert dequeued.returncode == 2 and "stale" not in dequeued.stderr
    assert run(tmp_path, reply(queued=True, **stale), queued=True).returncode == 1
    assert run(tmp_path, reply(**stale)).returncode == 1
    assert run(tmp_path, reply("MERGED", merged=False)).returncode == 0


def test_expected_head_must_be_the_merged_or_open_head(tmp_path):
    assert run(tmp_path, reply("MERGED"), sha=HEAD[:12]).returncode == 0
    merged_other = run(tmp_path, reply("MERGED", head="b" * 40), sha=HEAD[:12])
    assert merged_other.returncode == 2 and "not the expected commit" in merged_other.stderr
    open_other = run(tmp_path, reply(head="b" * 40), sha=HEAD[:12])
    assert open_other.returncode == 2 and "no longer the pull-request head" in open_other.stderr


@pytest.mark.parametrize("value", [
    "FAIL",
    "{bad",
    json.dumps({"data": {"repository": {"pullRequest": None}}}),
    json.dumps(reply(head="not-a-sha")),
    json.dumps(reply(state="SOMETHING_NEW")),
    json.dumps(reply(state=[])),
    json.dumps(reply("MERGED", merge="not-an-oid; secret")),
    json.dumps(reply("MERGED", merge=7)),
    json.dumps(reply(mergeCommit="secret")),
    json.dumps(reply(isInMergeQueue="yes")),
    json.dumps(reply(autoMergeRequest="secret")),
])
def test_bad_evidence_is_a_visible_failure_without_api_text(tmp_path, value):
    process = run(tmp_path, value)
    assert process.returncode == 2 and process.stdout == ""
    assert process.stderr.startswith("pr-merged: ") and "secret" not in process.stderr
