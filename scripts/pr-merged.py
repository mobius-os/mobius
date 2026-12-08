#!/usr/bin/env python3
"""Read-only GitHub pull-request merge observation, usable as a Wait command.

`gh pr view --json` exposes no merge-queue field, so one GraphQL query reads
the pull request's state, head, merge commit, merge-queue entry and auto-merge
request together. Exit 0 when merged, 1 silently while it is still open, 2 with
a diagnostic when it closed unmerged, the merged head is not the expected
commit, a --queued pull request is neither queued nor set to auto-merge, or the
observation is broken. Only current state is reported: no historical removal
reason or API error text is included.
"""

import argparse
import json
import re
import subprocess
import sys

SHA = re.compile(r"[0-9a-fA-F]{7,40}\Z")
OID = re.compile(r"[0-9a-fA-F]{40}\Z")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
TIMEOUT_SECONDS = 30
QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      state headRefOid mergeCommit { oid }
      isInMergeQueue autoMergeRequest { enabledAt }
    }
  }
}
"""


class MergeError(Exception):
    """The pull request will not merge as awaited; the message is safe for display."""


def query(repo, pr):
    owner, name = repo.split("/")
    try:
        process = subprocess.run(
            ["gh", "api", "graphql", "-f", "query=" + QUERY, "-f", "owner=" + owner,
             "-f", "name=" + name, "-F", f"number={pr}"],
            capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MergeError("Could not read the pull request; try again later.") from exc
    if process.returncode:
        raise MergeError("Could not read the pull request; verify access and try again later.")
    unreadable = MergeError("GitHub returned an unreadable pull-request response; try again later.")
    try:
        pull = json.loads(process.stdout)["data"]["repository"]["pullRequest"]
        state, head, queued = pull["state"], pull["headRefOid"], pull["isInMergeQueue"]
        merge_commit, auto_merge = pull["mergeCommit"], pull["autoMergeRequest"]
        merge_oid = None if merge_commit is None else merge_commit["oid"]
    except (ValueError, LookupError, TypeError) as exc:
        raise unreadable from exc
    if (state not in ("OPEN", "CLOSED", "MERGED") or type(queued) is not bool
            or not isinstance(head, str) or not OID.fullmatch(head)
            or not (auto_merge is None or isinstance(auto_merge, dict))
            or not (merge_oid is None or (isinstance(merge_oid, str) and OID.fullmatch(merge_oid)))):
        raise unreadable
    return {"state": state, "head": head, "merge_commit": merge_oid,
            "queued": queued, "auto_merge": auto_merge is not None}


def observe(repo, pr, expected_sha=None, *, queued=False):
    """Return the merged summary, None while still open, or raise MergeError."""
    facts = query(repo, pr)
    head_matches = expected_sha is None or facts["head"].lower().startswith(expected_sha.lower())
    if facts["state"] == "MERGED":
        if not head_matches:
            raise MergeError(f"Merged, but at head {facts['head'][:12]}, not the expected commit.")
        merged_as = f" as {facts['merge_commit'][:12]}" if facts["merge_commit"] else ""
        return f"Merged{merged_as} from head {facts['head'][:12]}."
    if facts["state"] != "OPEN":
        raise MergeError("The pull request was closed without merging.")
    if not head_matches:
        raise MergeError("The expected commit is no longer the pull-request head.")
    if queued and not facts["queued"] and not facts["auto_merge"]:
        raise MergeError("The pull request is open but not in the merge queue"
                         " or set to auto-merge; read its check conclusions.")
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queued", action="store_true",
                        help="fail once the PR is neither in the merge queue nor set to auto-merge")
    parser.add_argument("repo")
    parser.add_argument("pr")
    parser.add_argument("sha", nargs="?", help="optional expected head commit (7-40 hex characters)")
    args = parser.parse_args()
    if (not REPO.fullmatch(args.repo) or not args.pr.isdecimal() or int(args.pr) <= 0
            or (args.sha is not None and not SHA.fullmatch(args.sha))):
        parser.error("expected owner/repo, positive PR number, and optional 7-40 hexadecimal SHA characters")
    try:
        summary = observe(args.repo, args.pr, args.sha, queued=args.queued)
    except MergeError as exc:
        print("pr-merged: " + str(exc), file=sys.stderr)
        return 2
    if summary is None:
        return 1
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
