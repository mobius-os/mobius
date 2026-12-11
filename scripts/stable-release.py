#!/usr/bin/env python3
"""Decide and record one Stable release for .github/workflows/stable-release.yml.

A version tag on stable becomes a release in steps that are each safe to rerun:

  gate     the tag is a commit of stable and newer than every other release
  proof    the exact image that passed its launcher proof, by digest
  record   a draft release carrying release.json, before any image tag moves
  publish  the draft becomes the release, last

The draft is the record of a release in progress. Because it exists before the
image tags move, a later tag is always checked against an interrupted release,
and a rerun continues the same release without publishing a different image.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

IMAGE = "ghcr.io/mobius-os/mobius"
RECORD_NAME = "release.json"
PROOF_ARTIFACT = "image-proof"
IMAGE_WORKFLOW = "main-image.yml"
PROOF_POLLS = 120
PROOF_POLL_SECONDS = 30


class Refused(Exception):
    """This tag must not be released; the message says why."""


def run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=check, capture_output=True, text=True)


def git(*args: str) -> str:
    return run("git", *args).stdout.strip()


def gh_api(path: str, *args: str) -> str:
    return run("gh", "api", path, *args).stdout


def is_ancestor(older: str, newer: str) -> bool:
    return run("git", "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def tag_commit(tag: str) -> str | None:
    """The commit a fetched tag names, or None when no such tag exists."""
    found = run("git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", check=False)
    return found.stdout.strip() or None


def remote_tag_commit(tag: str) -> str | None:
    """The commit the tag names on GitHub now, peeled for an annotated tag."""
    lines = git("ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}").splitlines()
    commits = {ref: sha for sha, ref in (line.split("\t") for line in lines)}
    return commits.get(f"refs/tags/{tag}^{{}}") or commits.get(f"refs/tags/{tag}")


def require_tag_names(tag: str, sha: str) -> None:
    current = remote_tag_commit(tag)
    if current != sha:
        raise Refused(f"{tag} names {current or 'nothing'} on GitHub now, not the checked commit {sha}.")


def require_on_stable(tag: str, sha: str) -> None:
    git("fetch", "-q", "origin", "stable")
    if sha not in git("rev-list", "--first-parent", "FETCH_HEAD").splitlines():
        raise Refused(f"{tag} is not on stable.")


def read_record(release: dict) -> dict | None:
    """The release.json this workflow attached to a release, if it has one."""
    for asset in release.get("assets", []):
        if asset["name"] == RECORD_NAME:
            return json.loads(gh_api(asset["url"], "-H", "Accept: application/octet-stream"))
    return None


def own_state(release: dict | None, record: dict | None, tag: str, sha: str) -> str:
    """What is left to do for this tag: "new", "resume" or "done"."""
    if release is None:
        return "new"
    kind = "draft release" if release["draft"] else "release"
    if record is None:
        raise Refused(f"A {kind} named {tag} exists that this workflow did not create.")
    if record.get("commit") != sha:
        raise Refused(f"The {kind} {tag} records commit {record.get('commit')}, not {sha}.")
    return "resume" if release["draft"] else "done"


def blocking_releases(others: dict[str, str], sha: str, ancestor=is_ancestor) -> list[str]:
    """Tags of releases that this commit is not strictly newer than.

    `others` maps each other release's tag to its commit, drafts included: a
    draft is a release that started and may already have moved the image tags.
    """
    return sorted(
        tag for tag, commit in others.items()
        if commit == sha or not ancestor(commit, sha)
    )


def proof_state(conclusions: list[str]) -> str:
    """One image publication's standing: "success", "pending" or "failed".

    No visible run is pending: the tag can arrive before GitHub lists the run
    that the merge into stable started.
    """
    if "success" in conclusions:
        return "success"
    if not conclusions or "running" in conclusions:
        return "pending"
    return "failed"


def releases(repo: str) -> list[dict]:
    pages = json.loads(gh_api(f"repos/{repo}/releases", "--paginate", "--slurp"))
    return [release for page in pages for release in page]


def gate(repo: str, tag: str, sha: str) -> str:
    require_on_stable(tag, sha)
    require_tag_names(tag, sha)
    listed = releases(repo)
    own = next((r for r in listed if r["tag_name"] == tag), None)
    state = own_state(own, read_record(own) if own else None, tag, sha)
    others = {
        r["tag_name"]: commit for r in listed
        if r["tag_name"] != tag and (commit := tag_commit(r["tag_name"]))
    }
    blocking = blocking_releases(others, sha)
    if blocking:
        raise Refused(f"{tag} is not newer than these releases: {', '.join(blocking)}.")
    return state


def image_runs(repo: str, sha: str) -> list[dict]:
    path = f"repos/{repo}/actions/workflows/{IMAGE_WORKFLOW}/runs?head_sha={sha}"
    return json.loads(gh_api(path))["workflow_runs"]


def proven_digest(repo: str, run_id: int, sha: str) -> str:
    """The digest that run proved, from the artifact its last job uploaded."""
    with tempfile.TemporaryDirectory() as folder:
        run("gh", "run", "download", str(run_id), "--repo", repo, "--name", PROOF_ARTIFACT, "--dir", folder)
        proof = json.loads((Path(folder) / "image-proof.json").read_text(encoding="utf-8"))
    if proof.get("commit") != sha:
        raise Refused(f"The image proof of run {run_id} is for {proof.get('commit')}, not {sha}.")
    return proof["digest"]


def wait_for_proof(repo: str, sha: str, sleep=time.sleep) -> str:
    state = "pending"
    for _ in range(PROOF_POLLS):
        runs = image_runs(repo, sha)
        state = proof_state([run_["conclusion"] or "running" for run_ in runs])
        if state == "success":
            passed = next(run_ for run_ in runs if run_["conclusion"] == "success")
            return proven_digest(repo, passed["id"], sha)
        if state == "failed":
            raise Refused(f"The image publication for {sha} failed; rerun it before this release.")
        sleep(PROOF_POLL_SECONDS)
    raise Refused(f"No image publication for {sha} succeeded within 60 minutes.")


def record(repo: str, tag: str, sha: str, digest: str, state: str) -> None:
    """Write the draft and its release.json, or confirm a resumed one matches.

    This runs after the proof wait and before any image tag moves, so it checks
    again that the tag still names the commit this run validated.
    """
    require_tag_names(tag, sha)
    wanted = {"version": tag, "commit": sha, "image": f"{IMAGE}@{digest}"}
    if state == "resume":
        own = next(r for r in releases(repo) if r["tag_name"] == tag)
        if read_record(own) != wanted:
            raise Refused(f"The draft release {tag} records another image than the proven {digest}.")
        return
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / RECORD_NAME
        path.write_text(json.dumps(wanted, indent=2) + "\n", encoding="utf-8")
        run(
            "gh", "release", "create", tag, str(path), "--repo", repo, "--draft",
            "--verify-tag", "--generate-notes", "--title", f"Möbius {tag}",
        )


def publish(repo: str, tag: str, sha: str) -> None:
    require_tag_names(tag, sha)
    run("gh", "release", "edit", tag, "--repo", repo, "--draft=false")


def write_output(name: str, value: str) -> None:
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"{name}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("gate", "proof", "record", "publish"))
    parser.add_argument("--digest", default="")
    parser.add_argument("--state", default="")
    args = parser.parse_args()
    repo, tag, sha = (os.environ[name] for name in ("GITHUB_REPOSITORY", "GITHUB_REF_NAME", "GITHUB_SHA"))
    try:
        if args.step == "gate":
            write_output("state", gate(repo, tag, sha))
        elif args.step == "proof":
            write_output("digest", wait_for_proof(repo, sha))
        elif args.step == "record":
            record(repo, tag, sha, args.digest, args.state)
        else:
            publish(repo, tag, sha)
    except Refused as refusal:
        print(refusal, file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as failure:
        print(f"{' '.join(failure.cmd)} failed:\n{failure.stderr}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
