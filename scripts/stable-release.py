#!/usr/bin/env python3
"""Decide and record one Stable release for .github/workflows/stable-release.yml.

A version tag on stable becomes a release in steps that are each safe to rerun:

  gate     the tag is a built commit of stable and newer than every other release
  proof    the exact image that passed its launcher proof, by digest
  record   a draft release carrying release.json, before any image tag moves
  publish  the draft becomes the release, last

The draft is the record of a release in progress. The request that creates it
writes the version, commit and image into its notes, so a rerun knows its own
draft even when the release.json upload was interrupted: it finishes that
upload and promotes the image the draft names, without choosing a build again.
Only a draft that this workflow's token created is its own: the notes alone
never make a draft from anyone else promotable.
Because the draft exists before the image tags move, a later tag is always
checked against an interrupted release.

Two steps serve .github/workflows/main-image.yml: `tested` refuses a stable
commit that the merge queue did not test as merged, and `seed` names the
published release that a new image on stable must be upgrade-tested from.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

IMAGE = "ghcr.io/mobius-os/mobius"
RECORD_NAME = "release.json"
PROOF_ARTIFACT = "image-proof"
IMAGE_WORKFLOW = "main-image.yml"
TEST_WORKFLOW = "test.yml"
# The merge queue tests each group on a branch named after its target branch.
STABLE_QUEUE_PREFIX = "gh-readonly-queue/stable/"
# The app id GitHub gives GitHub Actions; a required check can name the app that reports it.
GITHUB_ACTIONS_APP_ID = 15368
PROOF_POLLS = 120
PROOF_POLL_SECONDS = 30
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# The tags an instance can follow. backend/app/platform_channel.py reads the
# release file with this same rule (test_stable_release pins them together),
# so a tag the workflow accepts is a tag Stable followers can read.
VERSION = re.compile(r"v[0-9]+(?:\.[0-9A-Za-z-]+)*")
# One line of the draft's notes, hidden where the notes are rendered.
INTENT = re.compile(r"<!-- mobius-stable-release (\{.*?\}) -->")
# The author GitHub gives a release that a workflow's own token creates.
WORKFLOW_AUTHOR = ("github-actions[bot]", "Bot")
# GitHub refuses a release body over 125000 characters. The notes are measured
# in UTF-8 bytes, never fewer than the characters, and kept well under it.
NOTES_LIMIT = 100_000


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


def stable_commits() -> list[str]:
    """The commits that merges added to stable itself, newest first."""
    git("fetch", "-q", "origin", "stable")
    return git("rev-list", "--first-parent", "FETCH_HEAD").splitlines()


def require_on_stable(tag: str, sha: str) -> None:
    if sha not in stable_commits():
        raise Refused(f"{tag} is not on stable.")


def release_record(tag: str, sha: str, digest: str) -> dict:
    return {"version": tag, "commit": sha, "image": f"{IMAGE}@{digest}"}


def recorded_digest(record: dict, tag: str, sha: str) -> str:
    """The digest a release record names, once it is exactly this release's."""
    digest = str(record.get("image", "")).removeprefix(f"{IMAGE}@")
    if not DIGEST.fullmatch(digest) or record != release_record(tag, sha, digest):
        raise Refused(f"The release record of {tag} does not name one image of {sha}.")
    return digest


def intent_note(wanted: dict) -> str:
    return f"<!-- mobius-stable-release {json.dumps(wanted, sort_keys=True)} -->"


def read_intent(release: dict) -> dict | None:
    """The release this workflow wrote into a draft's notes when it created it."""
    found = INTENT.search(release.get("body") or "")
    try:
        return json.loads(found.group(1)) if found else None
    except ValueError:
        return None


def record_asset(release: dict) -> dict | None:
    """A release's finished release.json upload; an interrupted one is no record."""
    return next((
        asset for asset in release.get("assets", [])
        if asset["name"] == RECORD_NAME and asset.get("state") == "uploaded"
    ), None)


def read_record(release: dict) -> dict | None:
    """The release.json this workflow attached to a release, if it has one."""
    asset = record_asset(release)
    return json.loads(gh_api(asset["url"], "-H", "Accept: application/octet-stream")) if asset else None


def author_of(release: dict) -> tuple[str | None, str | None]:
    author = release.get("author") or {}
    return author.get("login"), author.get("type")


def recorded(release: dict) -> dict | None:
    """What this workflow recorded for a release, or None when it made none.

    A draft is known by the intent in its notes, which exists from the request
    that created it; its release.json may still be missing. A resumed draft is
    promoted without a new proof, so the notes count only when this workflow's
    token wrote them: anyone who can create a release could copy the notes. A
    published release is read from the release.json it was published with.
    """
    if not release["draft"]:
        return read_record(release)
    return read_intent(release) if author_of(release) == WORKFLOW_AUTHOR else None


def own_state(release: dict | None, record: dict | None, tag: str, sha: str) -> str:
    """What is left to do for this tag: "new", "resume" or "done"."""
    if release is None:
        return "new"
    kind = "draft release" if release["draft"] else "release"
    if record is None:
        creator = author_of(release)[0] or "an unknown author"
        raise Refused(f"A {kind} named {tag} exists that this workflow did not create; {creator} created it.")
    if record.get("commit") != sha:
        raise Refused(f"The {kind} {tag} records commit {record.get('commit')}, not {sha}.")
    return "resume" if release["draft"] else "done"


def last_release_before(published: dict[str, str], sha: str, ancestor=is_ancestor) -> str | None:
    """The tag of the newest published release that this commit comes after."""
    newest = None
    for tag, commit in published.items():
        if commit == sha or not ancestor(commit, sha):
            continue
        if newest is None or ancestor(published[newest], commit):
            newest = tag
    return newest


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


def predecessor(repo: str, sha: str) -> dict | None:
    """The release.json of the Stable release an owner runs before this commit's.

    Only this workflow's published releases carry release.json. None is the
    first-release baseline: no Stable release is published yet.
    """
    stable = {r["tag_name"]: r for r in releases(repo) if not r["draft"] and record_asset(r)}
    published = {tag: tag_commit(tag) for tag in stable}
    unknown = sorted(tag for tag, commit in published.items() if commit is None)
    if unknown:
        # Choosing an older release instead would test the wrong upgrade.
        raise Refused(f"These published releases have no fetched tag: {', '.join(unknown)}.")
    tag = last_release_before(published, sha)
    if tag is None:
        return None
    found = read_record(stable[tag]) or {}
    recorded_digest(found, tag, published[tag])
    return found


def seed_outputs(repo: str, sha: str) -> dict[str, str]:
    """What the launcher proof of a new stable image installs first."""
    seed = predecessor(repo, sha)
    if seed is None:
        return {"seed": "null", "commit": "", "digest": ""}
    return {"seed": json.dumps(seed), "commit": seed["commit"], "digest": seed["image"].rpartition("@")[2]}


def required_checks(repo: str) -> set[str]:
    """The checks that the active rules of stable require before a merge.

    The merge queue reads the same rules when it decides to merge, so a check
    added to or removed from them is followed here without an edit. A rule can
    also name the app that must report the check. This step proves only checks
    that GitHub Actions reports from the Tests workflow, so a rule that expects
    another app is refused rather than met by a job of the same name.
    """
    pages = json.loads(gh_api(f"repos/{repo}/rules/branches/stable", "--paginate", "--slurp"))
    checks = [
        check
        for page in pages for rule in page if rule["type"] == "required_status_checks"
        for check in rule["parameters"]["required_status_checks"]
    ]
    foreign = sorted(
        check["context"] for check in checks
        if check.get("integration_id") not in (None, GITHUB_ACTIONS_APP_ID)
    )
    if foreign:
        raise Refused(
            f"Nothing was published: stable requires {', '.join(foreign)} from an app other "
            "than GitHub Actions, which this step cannot verify."
        )
    return {check["context"] for check in checks}


def queue_test_runs(repo: str, sha: str) -> list[dict]:
    """The merge queue's runs of the Tests workflow for exactly this commit.

    A pull request run tests its head on the base it saw, not the commit the
    queue added to stable, and main's queue tests a commit merged into main.
    Only a run of stable's own queue for this commit counts.
    """
    path = f"repos/{repo}/actions/workflows/{TEST_WORKFLOW}/runs?head_sha={sha}&event=merge_group"
    runs = json.loads(gh_api(path))["workflow_runs"]
    return [
        run_ for run_ in runs
        if run_["event"] == "merge_group" and run_["head_sha"] == sha
        and str(run_.get("head_branch") or "").startswith(STABLE_QUEUE_PREFIX)
    ]


def passed_jobs(repo: str, run_id: int) -> set[str]:
    """The names of a run's jobs whose latest attempt succeeded.

    A job reports its check under its own name, the name the rules require.
    """
    path = f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"
    pages = json.loads(gh_api(path, "--paginate", "--slurp"))
    return {job["name"] for page in pages for job in page["jobs"] if job["conclusion"] == "success"}


def require_queue_tested(repo: str, sha: str) -> None:
    """Refuse to publish a stable commit that the merge queue did not test as merged.

    The queue merges as soon as the required checks pass. The rest of its run,
    the browser suite, may still be running then, and may fail without holding
    the merge back, so the run's own conclusion proves nothing either way.
    """
    required = required_checks(repo)
    if not required:
        raise Refused(
            f"Nothing was published: stable requires no checks, so nothing shows the merge queue tested {sha}."
        )
    passed = set().union(*(passed_jobs(repo, run_["id"]) for run_ in queue_test_runs(repo, sha)))
    missing = sorted(required - passed)
    if missing:
        raise Refused(
            f"Nothing was published: no merge queue test run of {sha} passed {', '.join(missing)}. "
            "Stable must merge through its merge queue."
        )


def image_runs(repo: str, sha: str) -> list[dict]:
    """The image publications of a commit that ran for stable.

    Only a run for stable proves its launcher by digest and from the published
    release, so the run main made for the same commit is not a release proof.
    """
    path = f"repos/{repo}/actions/workflows/{IMAGE_WORKFLOW}/runs?head_sha={sha}&branch=stable"
    return json.loads(gh_api(path))["workflow_runs"]


def require_built_commit(repo: str, tag: str, sha: str) -> None:
    """Refuse a commit that no image publication will ever build.

    The merge queue can add several merges to stable in one update, and only
    the last commit of an update starts main-image.yml. The newest commit may
    still be waiting for GitHub to list its run; an older one with no run has
    none coming, so the proof wait would only run out.
    """
    commits = stable_commits()
    newer = commits[:commits.index(sha)]
    if not newer or image_runs(repo, sha):
        return
    built = next((commit for commit in reversed(newer) if image_runs(repo, commit)), None)
    raise Refused(
        f"{tag} names {sha}, which stable received together with later merges in one update. "
        f"Only the last commit of an update gets an image{f': {built}' if built else ''}. "
        "Tag the commit that was built, with a new version."
    )


def require_version_tag(tag: str) -> None:
    if not VERSION.fullmatch(tag):
        raise Refused(
            f"{tag} is not a version Stable instances can follow: "
            "use v, a number, then dot-separated letters, digits or hyphens, such as v1.2.3."
        )


def gate(repo: str, tag: str, sha: str) -> str:
    require_version_tag(tag)
    require_on_stable(tag, sha)
    require_tag_names(tag, sha)
    listed = releases(repo)
    own = next((r for r in listed if r["tag_name"] == tag), None)
    state = own_state(own, recorded(own) if own else None, tag, sha)
    others = {
        r["tag_name"]: commit for r in listed
        if r["tag_name"] != tag and (commit := tag_commit(r["tag_name"]))
    }
    blocking = blocking_releases(others, sha)
    if blocking:
        raise Refused(f"{tag} is not newer than these releases: {', '.join(blocking)}.")
    if state == "new":
        require_built_commit(repo, tag, sha)
    return state


def download_proof(repo: str, run_id: int) -> dict:
    """The artifact the last job of an image publication uploaded."""
    with tempfile.TemporaryDirectory() as folder:
        run("gh", "run", "download", str(run_id), "--repo", repo, "--name", PROOF_ARTIFACT, "--dir", folder)
        return json.loads((Path(folder) / "image-proof.json").read_text(encoding="utf-8"))


def proven_digest(repo: str, run_id: int, sha: str) -> str:
    """The digest that run proved, if its proof still holds for this release.

    The launcher proof upgraded from the release that was published when the
    image was built. A release published since then is what owners run now, and
    the upgrade from it to this image was never tested.
    """
    proof = download_proof(repo, run_id)
    if proof.get("commit") != sha:
        raise Refused(f"The image proof of run {run_id} is for {proof.get('commit')}, not {sha}.")
    seed, current = proof.get("seed"), predecessor(repo, sha)
    if seed != current:
        names = [found["version"] if found else "no Stable release" for found in (seed, current)]
        raise Refused(
            f"The image of {sha} was upgrade-tested from {names[0]}, but owners now run {names[1]}. "
            f"Rerun its image publication (run {run_id}), then this release."
        )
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


def write_record(folder: str, wanted: dict) -> str:
    path = Path(folder) / RECORD_NAME
    path.write_text(json.dumps(wanted, indent=2) + "\n", encoding="utf-8")
    return str(path)


def own_draft(repo: str, tag: str) -> dict:
    found = next((r for r in releases(repo) if r["tag_name"] == tag and r["draft"]), None)
    if found is None:
        raise Refused(f"The draft release {tag} is gone; rerun the release.")
    return found


def resume_draft(repo: str, tag: str, sha: str) -> str:
    """Finish the draft an earlier run left and return the digest it names.

    The draft is the only source of that digest: a rebuild of the same commit
    or an expired proof must not change or stop a release that already started.
    """
    own = own_draft(repo, tag)
    wanted = recorded(own)
    own_state(own, wanted, tag, sha)
    digest = recorded_digest(wanted, tag, sha)
    if read_record(own) is None:
        with tempfile.TemporaryDirectory() as folder:
            # --clobber replaces what an interrupted upload left under the name.
            run("gh", "release", "upload", tag, write_record(folder, wanted), "--repo", repo, "--clobber")
        own = own_draft(repo, tag)
    if read_record(own) != wanted:
        raise Refused(f"The release.json of the draft release {tag} is not the release its notes name.")
    return digest


def generated_notes(repo: str, tag: str, sha: str, previous: str) -> str:
    """GitHub's list of the changes from the release `previous` to this tag."""
    answer = gh_api(
        f"repos/{repo}/releases/generate-notes", "--method", "POST", "-f", f"tag_name={tag}",
        "-f", f"target_commitish={sha}", "-f", f"previous_tag_name={previous}",
    )
    return json.loads(answer)["body"]


def notes_size(text: str) -> int:
    return len(text.encode("utf-8"))


def capped_notes(intent: str, changes: str, more: str) -> str:
    """The intent whole, then as many whole lines of the changes as fit the limit.

    When lines are left out, the line `more` ends the notes.
    """
    notes = f"{intent}\n\n{changes}"
    if notes_size(notes) <= NOTES_LIMIT:
        return notes
    room = NOTES_LIMIT - notes_size(f"{intent}\n\n\n\n{more}")
    kept = []
    for line in changes.splitlines(keepends=True):
        room -= notes_size(line)
        if room < 0:
            break
        kept.append(line)
    return f"{intent}\n\n{''.join(kept).rstrip()}\n\n{more}"


def release_notes(repo: str, tag: str, sha: str, wanted: dict) -> str:
    """The draft's notes: the intent, then the changes since the last published release.

    GitHub's default range starts at the release it picks as previous; with
    none it lists the whole history, which passed the limit once. So the range
    starts at the published Stable release that the upgrade proof starts from,
    and the first release names its commit instead of listing all history.
    """
    intent = intent_note(wanted)
    previous = predecessor(repo, sha)
    if previous is None:
        return f"{intent}\n\nThe first Stable release of Möbius, built from https://github.com/{repo}/commit/{sha}."
    compare = f"https://github.com/{repo}/compare/{previous['version']}...{tag}"
    changes = generated_notes(repo, tag, sha, previous["version"])
    return capped_notes(intent, changes, f"The list is cut to fit GitHub's limit. All changes: {compare}")


def record(repo: str, tag: str, sha: str, digest: str, state: str) -> str:
    """Write the draft and its release.json, or finish a resumed one.

    Returns the digest to promote. This runs after the proof wait and before
    any image tag moves, so it checks again that the tag still names the commit
    this run validated.
    """
    require_tag_names(tag, sha)
    if state == "resume":
        resumed = resume_draft(repo, tag, sha)
        if digest and digest != resumed:
            raise Refused(f"The draft release {tag} records another image than the proven {digest}.")
        return resumed
    wanted = release_record(tag, sha, digest)
    recorded_digest(wanted, tag, sha)
    with tempfile.TemporaryDirectory() as folder:
        # The notes carry the intent in the request that creates the draft; the
        # file is uploaded by a second request that can fail on its own.
        notes = Path(folder) / "notes.md"
        notes.write_text(release_notes(repo, tag, sha, wanted), encoding="utf-8")
        run(
            "gh", "release", "create", tag, write_record(folder, wanted), "--repo", repo, "--draft",
            "--verify-tag", "--notes-file", str(notes), "--title", f"Möbius {tag}",
        )
    return digest


def publish(repo: str, tag: str, sha: str) -> None:
    require_tag_names(tag, sha)
    run("gh", "release", "edit", tag, "--repo", repo, "--draft=false")


def write_output(name: str, value: str) -> None:
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"{name}={value}\n")


def run_step(args: argparse.Namespace, repo: str, ref: str, sha: str) -> dict[str, str]:
    """Run one step and return the outputs its workflow reads."""
    if args.step == "gate":
        return {"state": gate(repo, ref, sha)}
    if args.step == "proof":
        return {"digest": wait_for_proof(repo, sha)}
    if args.step == "record":
        return {"digest": record(repo, ref, sha, args.digest, args.state)}
    if args.step == "seed":
        return seed_outputs(repo, sha)
    if args.step == "tested":
        require_queue_tested(repo, sha)
        return {}
    publish(repo, ref, sha)
    return {}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("gate", "proof", "record", "publish", "seed", "tested"))
    parser.add_argument("--digest", default="")
    parser.add_argument("--state", default="")
    args = parser.parse_args()
    repo, ref, sha = (os.environ[name] for name in ("GITHUB_REPOSITORY", "GITHUB_REF_NAME", "GITHUB_SHA"))
    try:
        for name, value in run_step(args, repo, ref, sha).items():
            write_output(name, value)
    except Refused as refusal:
        print(refusal, file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as failure:
        print(f"{' '.join(failure.cmd)} failed:\n{failure.stderr}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
