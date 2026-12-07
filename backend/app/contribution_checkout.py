"""Release and restore the local review checkout of a published pull request.

A review checkout under ``/data/contrib/<record-id>/worktree`` is a linked
worktree of a durable source repository (the live platform, an installed app,
or an owner clone under ``/data/worktrees``). Its branch and history already
live in that source; only the working files are a per-PR cost. Once the PR is
public and the checkout holds nothing beyond the pushed head, those files are
a regenerable copy, so they are released and rebuilt on demand.

Release removes only the working files: the branch stays in the source
repository, so a restore is a fast offline ``git worktree add``. When the
branch itself is gone (an older manual cleanup), restore fetches the PR head
from GitHub and recreates the branch at the exact recorded head. Neither
operation ever touches a checkout with unpublished work.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
from dataclasses import dataclass
from pathlib import Path

from app import app_git, git_checkout
from app.contribution_errors import ContributionSubmitError
from app.github_contribution_git import _validate_branch, _validate_repo_slug
from app.github_contributions import (
  _safe_equivalence_source_path,
  _staging_checkout,
)

_SHA = re.compile(r"[0-9a-f]{40}")
_PUBLISHED_STATUSES = frozenset({"open", "draft"})


@dataclass(frozen=True)
class Release:
  """Outcome of one release attempt; ``kept`` names why the files stay."""

  released: bool
  kept: str | None = None

  def as_dict(self) -> dict:
    return {"released": self.released, **({"kept": self.kept} if self.kept else {})}


def published_head(record: dict) -> str:
  """The head GitHub holds for this PR, as the record last observed it."""
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  for value in (record.get("last_submit_push_sha"), plan.get("head_sha")):
    candidate = str(value or "").strip().lower()
    if _SHA.fullmatch(candidate):
      return candidate
  return ""


def _plan(record: dict) -> dict:
  return record.get("plan") if isinstance(record.get("plan"), dict) else {}


def _published_pr(record: dict) -> bool:
  return (
    record.get("type") == "pr"
    and record.get("status") in _PUBLISHED_STATUSES
    and isinstance(record.get("number"), int)
    and record["number"] > 0
  )


def checkout_path(record: dict) -> Path | None:
  """The record's review checkout when it sits inside a staging root."""
  raw = _plan(record).get("repo_path")
  repo = _staging_checkout(raw)
  if repo is None or Path(raw) != repo:
    return None
  return repo


def source_repo(record: dict) -> Path:
  """The durable repository that owns the review branch."""
  return _safe_equivalence_source_path(_plan(record).get("source_repo_path"))


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
  return app_git._run(repo, *args, check=check)


def _out(repo: Path, *args: str) -> str:
  proc = _git(repo, *args, check=False)
  return proc.stdout.strip() if proc.returncode == 0 else ""


def _lock_reason(source: Path, repo: Path) -> str | None:
  """The reason ``repo`` is locked with in ``source``, or None when unlocked."""
  current = None
  for line in _out(source, "worktree", "list", "--porcelain").splitlines():
    if line.startswith("worktree "):
      current = line.removeprefix("worktree ").strip()
    elif current == str(repo) and (line == "locked" or line.startswith("locked ")):
      return line.removeprefix("locked").strip()
  return None


def _clear_stale_registration(source: Path, repo: Path) -> None:
  """Forget a registration whose folder was deleted without Git.

  Review checkouts are locked, so a hand-deleted one stays registered and
  blocks ``worktree add`` at the same path. Only an exact registration of
  this missing folder is cleared.
  """
  listing = _out(source, "worktree", "list", "--porcelain")
  registered = {
    line.removeprefix("worktree ").strip()
    for line in listing.splitlines() if line.startswith("worktree ")
  }
  if str(repo) not in registered or repo.exists():
    return
  _git(source, "worktree", "unlock", str(repo), check=False)
  _git(source, "worktree", "remove", "--force", str(repo))


def release_checkout(record: dict, *, kept_for: str | None = None) -> Release:
  """Remove a published PR's review files when GitHub already has all of them.

  Kept (with a reason) unless every condition holds: an open or draft PR that
  is not a stack layer (stacks land from their checkouts), no other unfinished
  contribution shares the folder, the folder is a linked worktree this record
  owns, its branch tip is exactly the published head, and nothing is modified
  or untracked, and no running program is working inside it (a test run or
  an agent reading a just-restored copy). Ignored build output goes with the
  files.
  """
  if not _published_pr(record):
    return Release(False, "not_published")
  if isinstance(_plan(record).get("stack"), dict):
    return Release(False, "stack")
  if kept_for:
    return Release(False, f"shared:{kept_for}")
  repo = checkout_path(record)
  if repo is None:
    return Release(False, "outside_staging")
  if not repo.exists():
    return Release(True)
  head = published_head(record)
  git_dir = git_checkout.linked_git_dir(repo)
  if (
    not head or git_dir is None
    or not git_checkout.linked_worktree_owns_checkout(repo, git_dir)
  ):
    return Release(False, "not_linked")
  try:
    source = source_repo(record)
  except ContributionSubmitError:
    return Release(False, "no_source")
  if app_git.primary_worktree_path(repo) != source.resolve():
    return Release(False, "not_linked")
  branch = str(_plan(record).get("branch") or "")
  if not branch or _out(repo, "symbolic-ref", "-q", "--short", "HEAD") != branch:
    return Release(False, "branch_moved")
  if _out(repo, "rev-parse", "HEAD") != head:
    return Release(False, "unpublished_commits")
  status = _git(repo, "status", "--porcelain=v1", "--untracked-files=all", check=False)
  if status.returncode != 0 or status.stdout.strip():
    return Release(False, "working_changes")
  if checkout_in_use(repo):
    return Release(False, "in_use")
  # No --force: Git itself refuses modified or untracked files (ignored build
  # output still goes), so an edit landing after the status check survives.
  lock_reason = _lock_reason(source, repo)
  _git(source, "worktree", "unlock", "--", str(repo), check=False)
  removed = _git(source, "worktree", "remove", "--", str(repo), check=False)
  if removed.returncode != 0:
    if lock_reason is not None and repo.exists():
      relock = ["worktree", "lock"]
      if lock_reason:
        relock += ["--reason", lock_reason]
      _git(source, *relock, "--", str(repo), check=False)
    return Release(False, "remove_refused")
  _remove_empty_record_folder(repo)
  return Release(True)


def checkout_in_use(repo: Path, proc_root: Path = Path("/proc")) -> bool:
  """Whether any process has its working directory inside ``repo``.

  An unchanged checkout can still be in use: tests running in it, or an
  agent that just restored it. Processes this server may not inspect are
  skipped; they belong to other users and never work in a review checkout.
  """
  target = repo.resolve()
  try:
    entries = list(proc_root.iterdir())
  except OSError:
    return False
  for entry in entries:
    if not entry.name.isdigit():
      continue
    try:
      cwd = Path(os.readlink(entry / "cwd"))
    except OSError:
      continue
    if cwd == target or cwd.is_relative_to(target):
      return True
  return False


def _remove_empty_record_folder(repo: Path) -> None:
  try:
    repo.parent.rmdir()
  except OSError:
    pass


def restore_checkout(record: dict, *, record_id: str) -> dict:
  """Rebuild a released review checkout at its recorded path and head.

  Present checkouts are left alone. The branch in the source repository is
  used when it still points at the published head; a missing branch is
  recreated at that head after fetching the PR from GitHub. A branch that
  moved elsewhere is refused rather than guessed about.
  """
  if not _published_pr(record):
    raise ContributionSubmitError(
      "Only an open or draft pull request's checkout can be restored.",
      code="not_published",
    )
  repo = checkout_path(record)
  if repo is None:
    raise ContributionSubmitError(
      "This contribution's checkout is not in the staging folder.",
      code="outside_staging",
    )
  if repo.exists():
    if git_checkout.checkout_ownership_error(repo):
      raise ContributionSubmitError(
        "The checkout folder exists but no longer owns its Git state.",
        code="checkout_ownership_mismatch",
      )
    return {"restored": False, "repo_path": str(repo)}
  head = published_head(record)
  branch = str(_plan(record).get("branch") or "")
  if not head or not branch:
    raise ContributionSubmitError(
      "The record has no published head or branch to restore.",
      code="missing_publication",
    )
  # The ledger is app- and agent-writable: validate every field that reaches
  # Git in the source repository before running any Git command there.
  try:
    branch = _validate_branch(branch)
    repo_slug = _validate_repo_slug(_plan(record).get("repo") or record.get("repo"))
  except ContributionSubmitError as exc:
    raise ContributionSubmitError(
      exc.message, code="invalid_record",
    ) from exc
  source = source_repo(record)
  tip = _out(source, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}")
  fetched = False
  if not tip:
    _fetch_pr_head(source, repo_slug, int(record["number"]), head)
    _git(source, "branch", "--no-track", "--", branch, head)
    fetched = True
  elif tip != head:
    raise ContributionSubmitError(
      "The local branch has moved away from the published pull request.",
      code="branch_moved",
      detail=f"{branch} is at {tip[:12]}, the PR was published at {head[:12]}.",
    )
  _clear_stale_registration(source, repo)
  repo.parent.mkdir(parents=True, exist_ok=True)
  _git(source, "worktree", "add", "--", str(repo), branch)
  _git(
    source, "worktree", "lock",
    "--reason", f"Contribute review {record_id}", "--", str(repo),
  )
  if _out(repo, "rev-parse", "HEAD") != head:
    raise ContributionSubmitError(
      "The restored checkout does not match the published head.",
      code="restore_mismatch",
    )
  return {"restored": True, "repo_path": str(repo), "fetched": fetched}


def _fetch_pr_head(source: Path, repo_slug: str, number: int, head: str) -> None:
  """Fetch the PR from GitHub and prove it still contains the published head.

  ``repo_slug`` is already validated; ``number`` is a positive integer.
  """
  # Imported here: the network-git module pulls in the whole publish stack.
  from app.github_contribution_git import _git as network_git

  temp_ref = f"refs/mobius-restore/pr-{number}-{secrets.token_hex(6)}"
  try:
    network_git(
      source, "fetch", "--no-tags", "--force",
      f"https://github.com/{repo_slug}.git",
      f"+refs/pull/{number}/head:{temp_ref}",
    )
    ancestor = _git(source, "merge-base", "--is-ancestor", head, temp_ref, check=False)
    if ancestor.returncode != 0:
      raise ContributionSubmitError(
        "GitHub's copy of this pull request no longer contains the published head.",
        code="restore_mismatch",
      )
  finally:
    _git(source, "update-ref", "-d", temp_ref, check=False)
