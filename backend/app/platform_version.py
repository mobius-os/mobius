"""Settings' Version row: the release channel, the code it runs, local changes.

One fetch-free answer to "what does this instance follow, and how does its
code differ from it". ``platform_update.release_baseline`` names the release
the channel follows and the newest official commit the checkout contains.
Local changes are everything the checkout adds on top of that commit,
committed or not: measuring from the installed commit rather than the newest
release keeps an update that is only available from reading as a local
change. Like ``source_status`` this returns metadata, plus one bounded diff
when the owner asks for it, and never fetches.

Both answers read one ``source_status.working_tree_snapshot``: the summary
names its tree, and the diff is shown only for that same tree, so the file
list, the patch and the counts the owner read always describe the same files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal, TypedDict

from app import app_git, platform_activation, platform_update, source_status


class RunningVersion(TypedDict):
  # The newest official commit the checkout contains, and its commit time.
  sha: str
  committed_at: str | None
  # The Stable release name when that commit is the newest Stable release.
  version: str | None
  # Changes the followed release has that this code lacks; None while the
  # channel waits, because it offers nothing then.
  behind: int | None


class LocalChanges(TypedDict):
  head_sha: str
  comparison_sha: str
  # The working tree the counts describe, untracked files included.
  tree_sha: str
  # Local commits (not merges); None when Git could not count them.
  commits: int | None
  # Whether files differ from the commit: Return saves them as one change.
  uncommitted: bool
  files: int
  insertions: int
  deletions: int
  # Nested Git checkouts with no commit yet: left out of the counts and the
  # diff, and named here so the owner knows they were not read.
  left_out: list[str]


class StableRelease(TypedDict):
  sha: str
  version: str | None


class VersionView(TypedDict):
  channel: str | None
  stable_available: bool
  waiting: str | None
  stable_release: StableRelease | None
  running: RunningVersion | None
  local: LocalChanges | None
  # Why ``local`` is None: no official commit to compare with yet
  # (``no_comparison``), or the working tree could not be read
  # (``unreadable``).
  local_unavailable: Literal["no_comparison", "unreadable"] | None
  # Saved sets of local changes Return kept (``platform_update.saved_change_sets``).
  saved: int


class VersionDiff(TypedDict):
  head_sha: str
  comparison_sha: str
  tree_sha: str
  files: list[dict]
  files_truncated: bool
  left_out: list[str]
  diff: str
  diff_truncated: bool


class VersionSnapshotChanged(Exception):
  """The checkout or its baseline moved since the owner read the summary."""


def _count(repo: Path, *revisions: str) -> int | None:
  proc = source_status._git(repo, "rev-list", "--count", "--no-merges", *revisions, "--")
  value = proc.stdout.strip()
  return int(value) if proc.returncode == 0 and value.isdigit() else None


def _snapshot(repo: Path) -> tuple[platform_update.ReleaseBaseline, str | None]:
  return platform_update.release_baseline(repo), source_status._rev(repo, "HEAD")


def version_view(repo: Path = platform_update.PLATFORM_REPO) -> VersionView:
  """The channel, the running version and the size of the local changes."""
  baseline, head = _snapshot(repo)
  installed = baseline.installed_sha
  running = None
  if installed:
    followed = baseline.followed_sha
    running = RunningVersion(
      sha=installed,
      committed_at=baseline.installed_committed_at,
      version=baseline.stable_version if installed == baseline.stable_sha else None,
      behind=(
        _count(repo, f"{installed}..{followed}")
        if followed and not baseline.waiting else None
      ),
    )
  local = None
  unavailable = "no_comparison" if not installed else "unreadable"
  if head and installed:
    with source_status.working_tree_snapshot(repo) as snapshot:
      changed = snapshot.inventory(installed) if snapshot else None
    if snapshot and changed["available"]:
      unavailable = None
      # Official commits beyond the installed one (a newer release merged by
      # hand, or Stable's own merges) are not the owner's changes.
      official = [f"^{tip}" for tip in app_git.official_history(repo)]
      local = LocalChanges(
        head_sha=head,
        comparison_sha=installed,
        tree_sha=snapshot.tree,
        commits=_count(repo, head, f"^{installed}", *official),
        uncommitted=snapshot.tree != platform_update._commit_tree_oid(repo, head),
        files=changed["files"],
        insertions=changed["insertions"],
        deletions=changed["deletions"],
        left_out=list(snapshot.left_out),
      )
  return VersionView(
    channel=baseline.channel,
    # A hosted instance takes its release from the account service, which
    # serves Main only (``set_release_channel`` refuses Stable there).
    stable_available=platform_activation.deployment_kind() != "railway",
    waiting=baseline.waiting,
    stable_release=(
      StableRelease(sha=baseline.stable_sha, version=baseline.stable_version)
      if baseline.stable_sha else None
    ),
    running=running,
    local=local,
    local_unavailable=unavailable,
    saved=platform_update.saved_change_count(repo),
  )


def version_diff(
  repo: Path = platform_update.PLATFORM_REPO, *, head: str, comparison: str, tree: str,
) -> VersionDiff:
  """The local changes as a file list and one bounded unified diff.

  ``head``, ``comparison`` and ``tree`` are the summary the owner read. A
  commit, baseline or working-tree file that changed since raises
  ``VersionSnapshotChanged`` rather than showing a diff the summary did not
  describe; otherwise the file list and the patch both come from that tree.
  """
  baseline, current = _snapshot(repo)
  with source_status.working_tree_snapshot(repo) as snapshot:
    if snapshot is None:
      raise RuntimeError("the working tree could not be read")
    if current != head or baseline.installed_sha != comparison or snapshot.tree != tree:
      raise VersionSnapshotChanged
    changed = snapshot.inventory(comparison)
    if not changed["available"]:
      raise RuntimeError("the local changes could not be listed")
    diff, truncated = snapshot.diff(comparison)
  return VersionDiff(
    head_sha=head,
    comparison_sha=comparison,
    tree_sha=tree,
    files=changed["paths"],
    files_truncated=changed["truncated"],
    left_out=list(snapshot.left_out),
    diff=diff,
    diff_truncated=truncated,
  )
