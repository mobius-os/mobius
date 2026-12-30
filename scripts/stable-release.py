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

Three steps serve .github/workflows/main-image.yml: `tested` refuses a stable
commit that the merge queue did not test as merged, `seed` names the published
release that a new image on stable must be upgrade-tested from, and `tag` gives
the merge of a version branch its version once its image is proven.

Two steps serve .github/workflows/release-to-stable.yml, which makes that
version branch: `choose` picks the commit of main and the version, and
`propose` opens or updates the pull request into stable.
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
# The job of IMAGE_WORKFLOW that records the proof.
PROOF_JOB = "prove"
IMAGE_WORKFLOW = "main-image.yml"
TEST_WORKFLOW = "test.yml"
RELEASE_WORKFLOW = "stable-release.yml"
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
# The branch of one version. Merging it into stable is the approval to release
# it; any other branch merged into stable waits for a tag made by hand.
VERSION_BRANCH = re.compile(r"release/(v[0-9]+\.[0-9]+\.[0-9]+)")
NUMBERED = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")
# What people write for owners stands between these lines of the pull request.
OWNER_TEXT = ("<!-- text for owners: start -->", "<!-- text for owners: end -->")
OWNER_HINT = (
    "<!-- Optional. What you write here is published at the top of the release: what owners get, "
    "or what they must know before they update. -->"
)
# GitHub refuses a pull request body over 65536 characters.
PULL_CHANGES_LIMIT = 40_000
# How GitHub ends each line of its generated notes, and how a squash merge ends its subject.
CREDIT = re.compile(r"(?: by @\S+ in https://\S+| \(#\d+\))+$", re.MULTILINE)
# The section of those notes that names each first-time contributor again.
NEW_CONTRIBUTORS = re.compile(r"^## New Contributors\n(?:\* .*\n?)*", re.MULTILINE)
# A code span, or outside one an @name, which notifies, or a #number, which links.
MENTION = re.compile(r"(`[^`\n]*`)|((?<![\w.])@\w[\w/-]*|(?:[\w.-]+/[\w.-]+)?#\d+)")
DISPATCH_TRIES = 6
DISPATCH_WAIT_SECONDS = 5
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

    The queue merges as soon as the required checks pass. A job that is not
    required may still be running then, and may fail without holding the merge
    back, so the run's own conclusion proves nothing either way.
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


def proof_conclusion(repo: str, run_: dict) -> str:
    """How one image publication concluded as a proof: its proof job decides.

    A run on stable goes on to tag a version branch's merge. That job must not
    take the proof back when it fails, or the built commit could not be tagged.
    """
    if run_["conclusion"] == "success" or PROOF_JOB in passed_jobs(repo, run_["id"]):
        return "success"
    return run_["conclusion"] or "running"


def wait_for_proof(repo: str, sha: str, sleep=time.sleep) -> str:
    state = "pending"
    for _ in range(PROOF_POLLS):
        runs = image_runs(repo, sha)
        conclusions = [proof_conclusion(repo, run_) for run_ in runs]
        state = proof_state(conclusions)
        if state == "success":
            return proven_digest(repo, runs[conclusions.index("success")]["id"], sha)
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


def capped_notes(intent: str, changes: str, more: str, limit: int | None = None) -> str:
    """The intent whole, then as many whole lines of the changes as fit the limit.

    When lines are left out, the line `more` ends the notes.
    """
    limit = NOTES_LIMIT if limit is None else limit
    notes = f"{intent}\n\n{changes}"
    if notes_size(notes) <= limit:
        return notes
    room = limit - notes_size(f"{intent}\n\n\n\n{more}")
    kept = []
    for line in changes.splitlines(keepends=True):
        room -= notes_size(line)
        if room < 0:
            break
        kept.append(line)
    return f"{intent}\n\n{''.join(kept).rstrip()}\n\n{more}"


def owner_text(body: str | None) -> str:
    """What people wrote for owners in a release pull request, without comments."""
    start, end = OWNER_TEXT
    _, found, rest = (body or "").partition(start)
    text, closed, _ = rest.partition(end)
    return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL).strip() if found and closed else ""


def merged_pull(repo: str, sha: str) -> dict | None:
    """The pull request whose merge into stable made exactly this commit."""
    pulls = json.loads(gh_api(f"repos/{repo}/commits/{sha}/pulls"))
    return next((
        pull for pull in pulls
        if pull["base"]["ref"] == "stable" and pull.get("merged_at") and pull.get("merge_commit_sha") == sha
    ), None)


def version_branch(repo: str, pull: dict) -> str | None:
    """The version a pull request's branch names, when the branch is this repository's own."""
    head = pull["head"]
    named = VERSION_BRANCH.fullmatch(head["ref"])
    own = (head.get("repo") or {}).get("full_name") == repo
    return named.group(1) if named and own else None


def release_notes(repo: str, tag: str, sha: str, wanted: dict) -> str:
    """The draft's notes: the intent, what people wrote for owners, then the
    changes since the last published release.

    GitHub's default range starts at the release it picks as previous; with
    none it lists the whole history, which passed the limit once. So the range
    starts at the published Stable release that the upgrade proof starts from,
    and the first release names its commit instead of listing all history.
    """
    written = owner_text((merged_pull(repo, sha) or {}).get("body"))
    # The intent stays first: it is found by its first match.
    intent = "\n\n".join(filter(None, (intent_note(wanted), written)))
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


def version_number(tag: str) -> tuple[int, ...] | None:
    numbered = NUMBERED.fullmatch(tag)
    return tuple(map(int, numbered.groups())) if numbered else None


def released_versions(repo: str) -> list[str]:
    """The versions of the releases this workflow published or started."""
    return [r["tag_name"] for r in releases(repo) if r["draft"] or record_asset(r)]


def latest_number(released: list[str]) -> tuple[int, ...]:
    return max(filter(None, map(version_number, released)), default=(0, 0, 0))


def is_newer(repo: str, version: str) -> bool:
    """Whether owners on Stable would see this version as a step up."""
    return version_number(version) > latest_number(released_versions(repo))


def branched_versions() -> set[str]:
    """The versions that have a release branch on GitHub, merged or not."""
    refs = git("ls-remote", "origin", "refs/heads/release/*").splitlines()
    found = (VERSION_BRANCH.fullmatch(line.split("\t")[1].removeprefix("refs/heads/")) for line in refs)
    return {named.group(1) for named in found if named}


def next_version(released: list[str], taken: set[str], typed: str) -> str:
    """The version to make: the typed one, or the last release's next number.

    `taken` holds every tag name and every version that has a branch. A release
    that failed keeps its tag, which cannot move, or its branch, which cannot
    be made again, so counting on skips its number.
    """
    latest = latest_number(released)
    if typed:
        version = typed if typed.startswith("v") else f"v{typed}"
        number = version_number(version)
        if number is None:
            raise Refused(f"{typed} is not a version: use three numbers, such as v1.2.3.")
        if number <= latest or version in taken:
            raise Refused(f"{version} is taken or not newer than the last release, v{'.'.join(map(str, latest))}.")
        return version
    major, minor, patch = latest
    while (version := f"v{major}.{minor}.{(patch := patch + 1)}") in taken:
        pass
    return version


def open_release(repo: str) -> dict | None:
    """The one open pull request that brings a release branch into stable.

    Refused when its version can no longer be released, as when an urgent fix
    was released under that number by hand while it was open.
    """
    pulls = json.loads(gh_api(f"repos/{repo}/pulls?base=stable&state=open&per_page=100"))
    found = [pull for pull in pulls if pull["head"]["ref"].startswith("release/")]
    by_hand = [pull for pull in found if version_branch(repo, pull) is None]
    if by_hand or len(found) > 1:
        numbers = ", ".join(f"#{pull['number']}" for pull in (by_hand or found))
        raise Refused(f"Another release is open: {numbers}. Merge or close it first, then run this again.")
    if not found:
        return None
    version = version_branch(repo, found[0])
    if remote_tag_commit(version) or not is_newer(repo, version):
        raise Refused(
            f"#{found[0]['number']} is open for {version}, which is already tagged or not newer than the last "
            "release. Close it, then run this again."
        )
    return found[0]


def main_image_states(repo: str) -> dict[str, str]:
    """The standing of the image publication of each recent commit of main."""
    path = f"repos/{repo}/actions/workflows/{IMAGE_WORKFLOW}/runs?branch=main&per_page=100"
    conclusions: dict[str, list[str]] = {}
    for run_ in json.loads(gh_api(path))["workflow_runs"]:
        conclusions.setdefault(run_["head_sha"], []).append(run_["conclusion"] or "running")
    return {sha: proof_state(found) for sha, found in conclusions.items()}


def choose_commit(commits: list[str], states: dict[str, str]) -> str:
    """The newest of main's commits, newest first, whose image passed its start test."""
    chosen = next((sha for sha in commits if states.get(sha) == "success"), None)
    if chosen is None:
        raise Refused("No recent commit of main has an image that passed its start test.")
    return chosen


def choose(repo: str, typed: str) -> dict[str, str]:
    """What the workflow releases, decided before the browser tests run."""
    git("fetch", "-q", "--tags", "origin", "main", "stable")
    commits = git("rev-list", "--first-parent", "--max-count=100", "origin/main").splitlines()
    commit = choose_commit(commits, main_image_states(repo))
    if is_ancestor(commit, "origin/stable"):
        raise Refused(f"Stable already has everything on main up to {commit}, the newest commit with a tested image.")
    require_nothing_only_on_stable(commit)
    pull = open_release(repo)
    if pull is not None:
        version = version_branch(repo, pull)
        if typed and typed.removeprefix("v") != version.removeprefix("v"):
            raise Refused(f"{version} is open as #{pull['number']}. Merge or close it before making {typed}.")
        if is_ancestor(commit, pull["head"]["sha"]):
            raise Refused(f"#{pull['number']} already has {commit}, the newest commit of main with a tested image.")
    else:
        taken = set(git("tag", "--list").splitlines()) | branched_versions()
        version = next_version(released_versions(repo), taken, typed)
    return {"commit": commit, "version": version}


def require_nothing_only_on_stable(commit: str) -> None:
    """Refuse when stable has a change that main lacks.

    The release is the tree of a commit of main, the one the browser tests ran
    on. A fix made only on stable would be lost in it, so it goes to main first.
    """
    merged = run("git", "merge-tree", "--write-tree", "origin/stable", commit, check=False)
    if merged.returncode == 1:
        # Git cannot tell a fix that main lacks from one that main has and changed again.
        raise Refused(
            "Stable and main changed the same lines, so check by hand that main has every fix of stable. "
            f"`git cherry -v {commit} origin/stable` marks the ones it surely has with a minus; look at the others, "
            "and bring a missing one to main first. When main has them all, make a branch from stable, run "
            "`git merge -X theirs <commit>` on it with main's newest commit of those fixes, and merge the branch into "
            "stable. That releases nothing. Then run this again."
        )
    merged.check_returncode()
    if merged.stdout.split()[0] != git("rev-parse", f"{commit}^{{tree}}"):
        raise Refused("Stable has changes that main lacks. Bring them to main first, so that this release keeps them.")


def titles_only(changes: str) -> str:
    """A list of changes that notifies nobody and marks no pull request."""
    titles = CREDIT.sub("", NEW_CONTRIBUTORS.sub("", changes))
    return MENTION.sub(lambda found: found.group(1) or f"`{found.group(2)}`", titles)


def left_out(commit: str) -> str:
    """The newer changes of main that this release does not have, for its description."""
    newer = titles_only(git("log", "--first-parent", "--format=- %s", f"{commit}..origin/main"))
    if not newer:
        return ""
    return (
        "## Not in this release\n\nThese changes are newer on `main`, but the image of none of them has passed "
        f"its start test yet:\n\n{newer}\n\nTo include them, run **Release to Stable** again once it has.\n\n"
    )


def pull_body(repo: str, version: str, commit: str, written: str) -> str:
    start, end = OWNER_TEXT
    published = [r["tag_name"] for r in releases(repo) if not r["draft"] and record_asset(r)]
    previous = max(published, key=lambda name: version_number(name) or (0,), default=None)
    # Titles only: a name or a link here would notify every author and mark
    # every pull request, each time the workflow runs.
    changes = titles_only(generated_notes(repo, version, commit, previous)) if previous else ""
    head = (
        f"**Merging this releases {version} to everyone on Stable.** GitHub then builds the final image, tests it "
        "and publishes the version. If the image fails, nothing is released.\n\n"
        f"This is `main` at {commit}. The browser tests passed on it.\n\n"
        f"{left_out(commit)}"
        f"## For owners\n\n{start}\n{written or OWNER_HINT}\n{end}"
    )
    return capped_notes(head, changes, "The list is cut to fit GitHub's limit.", notes_size(head) + PULL_CHANGES_LIMIT)


def dispatch(repo: str, workflow: str, ref: str, sleep=time.sleep) -> None:
    """Start a workflow on a ref that was made a moment ago.

    What the workflow token does starts no workflow by itself; this is GitHub's
    exception. The new ref can take a moment to be known.
    """
    for attempt in range(DISPATCH_TRIES):
        done = run("gh", "workflow", "run", workflow, "--repo", repo, "--ref", ref, check=False)
        if done.returncode == 0:
            return
        if attempt + 1 < DISPATCH_TRIES:
            sleep(DISPATCH_WAIT_SECONDS)
    raise Refused(f"{workflow} could not be started on {ref}: {done.stderr.strip()}")


def release_commit(repo: str, version: str, commit: str, start: str) -> str:
    """A commit on GitHub with exactly `commit`'s tree, on top of `start`."""
    parents = [start] if is_ancestor("origin/stable", start) else [start, git("rev-parse", "origin/stable")]
    fields = [f"parents[]={parent}" for parent in (*parents, commit)]
    answer = gh_api(
        f"repos/{repo}/git/commits", "--method", "POST",
        "-f", f"message=Stable release {version}: main at {commit[:9]}",
        "-f", f"tree={git('rev-parse', f'{commit}^{{tree}}')}",
        *(part for field in fields for part in ("-f", field)),
    )
    return json.loads(answer)["sha"]


def propose(repo: str, version: str, commit: str) -> None:
    """Open the version's pull request into stable, or bring the open one up to date.

    Everything is decided again: the browser tests took a while.
    """
    git("fetch", "-q", "--tags", "origin", "main", "stable")
    require_nothing_only_on_stable(commit)
    branch = f"release/{version}"
    pull = open_release(repo)
    if pull is not None and pull["head"]["ref"] != branch:
        raise Refused(f"#{pull['number']} was opened meanwhile. Merge or close it first, then run this again.")
    if not is_newer(repo, version):
        raise Refused(f"A release as new as {version} was made meanwhile. Run this again for the next version.")
    # Written before anything is created, so a failure here leaves nothing behind.
    title, body = f"Stable release {version}", pull_body(repo, version, commit, owner_text((pull or {}).get("body")))
    if pull is None:
        if git("ls-remote", "origin", f"refs/heads/{branch}", f"refs/tags/{version}"):
            raise Refused(f"{version} already has a branch or a tag. Delete the unused branch, or type another version.")
        head = release_commit(repo, version, commit, git("rev-parse", "origin/stable"))
        gh_api(f"repos/{repo}/git/refs", "--method", "POST", "-f", f"ref=refs/heads/{branch}", "-f", f"sha={head}")
    else:
        git("fetch", "-q", "origin", branch)
        start = git("rev-parse", "FETCH_HEAD")
        # The last parent is the commit of main that the branch is so far.
        so_far = git("rev-parse", f"{start}^@").splitlines()[-1]
        if git("rev-parse", f"{start}^{{tree}}") != git("rev-parse", f"{so_far}^{{tree}}"):
            raise Refused(f"#{pull['number']} has changes of its own, which an update would drop. Bring them to main first.")
        head = release_commit(repo, version, commit, start)
        gh_api(f"repos/{repo}/git/refs/heads/{branch}", "--method", "PATCH", "-f", f"sha={head}", "-F", "force=false")
    if pull is None:
        answer = gh_api(
            f"repos/{repo}/pulls", "--method", "POST", "-f", f"title={title}", "-f", f"body={body}",
            "-f", f"head={branch}", "-f", "base=stable",
        )
    else:
        answer = gh_api(f"repos/{repo}/pulls/{pull['number']}", "--method", "PATCH", "-f", f"body={body}")
    dispatch(repo, TEST_WORKFLOW, branch)
    summary(f"[{title}]({json.loads(answer)['html_url']}) is ready. Merge it into stable to release it.")


def buried_version(repo: str, sha: str) -> str | None:
    """A version merged into stable under `sha` in the same update, still untagged.

    Only the last commit of an update starts main-image.yml, so that merge has
    no image and no run of its own to report it. The first commit under `sha`
    with a run of its own ends the update.
    """
    commits = stable_commits()
    for commit in commits[commits.index(sha) + 1:]:
        pull = merged_pull(repo, commit)
        if pull is None or image_runs(repo, commit):
            break
        version = version_branch(repo, pull)
        if version and remote_tag_commit(version) is None:
            return version
    return None


def tag(repo: str, sha: str) -> None:
    """Give a merged version branch its version and start its release.

    Safe to repeat: a tag that already names this commit is kept, and the
    release continues or finds itself done.
    """
    pull = merged_pull(repo, sha)
    version = version_branch(repo, pull) if pull else None
    if version is None:
        if buried := buried_version(repo, sha):
            raise Refused(
                f"{buried} was merged, but stable received it together with later merges in one update, so only "
                f"this commit has an image and nothing is released. To release this commit as {buried}: "
                f"git tag {buried} {sha} && git push origin {buried}"
            )
        summary("This merge is not of a release/v1.2.3 branch, so nothing is released until someone tags it.")
        return
    named = remote_tag_commit(version)
    if named is None:
        if not is_newer(repo, version):
            raise Refused(
                f"{version} was merged, but it is not newer than the last release, so nothing is released. "
                f"To release this commit, push a tag with a higher version for it: git tag v1.2.3 {sha}"
            )
        gh_api(f"repos/{repo}/git/refs", "--method", "POST", "-f", f"ref=refs/tags/{version}", "-f", f"sha={sha}")
    elif named != sha:
        raise Refused(f"{version} already names {named}, not this merge.")
    dispatch(repo, RELEASE_WORKFLOW, version)
    summary(f"{version} is tagged, and its release has started.")


def summary(text: str) -> None:
    print(text)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as out:
            out.write(f"{text}\n")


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
    if args.step == "choose":
        return choose(repo, args.version.strip())
    if args.step == "propose":
        propose(repo, args.version, args.commit)
        return {}
    if args.step == "tag":
        tag(repo, sha)
        return {}
    publish(repo, ref, sha)
    return {}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=(
        "gate", "proof", "record", "publish", "seed", "tested", "choose", "propose", "tag",
    ))
    parser.add_argument("--version", default="")
    parser.add_argument("--commit", default="")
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
