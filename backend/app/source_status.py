"""Fetch-free aggregate Git status for Contribute's Sources view.

The Contribute app needs one narrow answer — how the live platform and each
installed app relate to the update source already recorded on disk.  Granting
it the general filesystem capability would be much broader than that question,
so this module returns metadata only: refs, ancestry counts, source-diff
magnitudes, and working-tree counts/path names.  It never fetches, writes, or
returns source contents.

Platform compares ``HEAD`` with ``origin/main``.  Apps keep their
installer-owned ``upstream`` branch as the installed baseline, while also
reporting last-fetched ``origin`` and configured GitHub-fork topology.  Nothing
here fetches, so every remote relationship is a view of refs already on disk,
not a promise that GitHub or the catalog was checked just now.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import app_git
from app.config import get_settings

_GIT_TIMEOUT = 8
_DIFF_PREVIEW_BYTES = 800_000
_PLATFORM_REPO = "mobius-os/mobius"
_EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
# Filenames and numstat counts are safe metadata (never source contents). Keep
# a generous ceiling so Contribute can offer a truthful "Show all files" for
# normal projects while still bounding pathological repositories.
_PATH_PREVIEW = 500
# Contribute asks which local paths moved since each active proposal's recorded
# source commit. Bound that list like every other input to this metadata route.
_SINCE_LIMIT = 64
_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")
_GITHUB_HTTPS = re.compile(
  r"^https://github\.com/([^/]+)/([^/#]+?)(?:\.git)?/?$", re.IGNORECASE,
)
_GITHUB_SSH = re.compile(
  r"^(?:ssh://git@github\.com/|git@github\.com:)([^/]+)/([^/#]+?)(?:\.git)?$",
  re.IGNORECASE,
)
_RAW_GITHUB = re.compile(
  r"^https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/", re.IGNORECASE,
)


def _git_env(repo: Path, overlay: Mapping[str, str] | None = None) -> dict[str, str]:
  """Scrub inherited git pointers and stop discovery above this repository.

  ``overlay`` sets this module's own pointers, such as a snapshot's private
  index and object store."""
  env = dict(os.environ)
  for name in (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR", "GIT_NAMESPACE",
  ):
    env.pop(name, None)
  env["GIT_CEILING_DIRECTORIES"] = str(repo.resolve().parent)
  # Status is read-only: never refresh the index, so an abandoned or timed-out
  # read cannot leave index.lock behind for the next writer.
  env["GIT_OPTIONAL_LOCKS"] = "0"
  env.update(overlay or {})
  return env


def _git(
  repo: Path, *args: str, stdin: str | None = None,
  env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
  try:
    return subprocess.run(
      ["git", "-C", str(repo), *args], input=stdin, capture_output=True,
      text=True, errors="replace", timeout=_GIT_TIMEOUT, check=False,
      env=_git_env(repo, env),
    )
  except (OSError, subprocess.TimeoutExpired) as exc:
    return subprocess.CompletedProcess(
      ["git", "-C", str(repo), *args], 1, "", str(exc),
    )


def _rev(repo: Path, ref: str) -> str | None:
  proc = _git(repo, "rev-parse", "--verify", ref)
  value = proc.stdout.strip()
  return value if proc.returncode == 0 and value else None


def _canonical_repo(url: str | None) -> str | None:
  """Turn common GitHub remote/manifest URLs into ``owner/repo``."""
  if not url:
    return None
  raw = url.strip()
  for pattern in (_GITHUB_HTTPS, _GITHUB_SSH, _RAW_GITHUB):
    match = pattern.match(raw)
    if match:
      return f"{match.group(1)}/{match.group(2).removesuffix('.git')}"
  return None


def _install_managed_paths(
  repo: Path, left: str, right: str, paths: list[str],
) -> set[str]:
  """Recognize the installer's source-tree adaptations.

  Installed apps deliberately replace ``.gitignore``, normalize executable
  entrypoints, and omit manifest-managed build assets from the editable main
  tree.  Those changes are real Git differences, but presenting them as owner
  customization makes a clean install look modified.  The install commit is
  the durable provenance signal; ``.gitignore`` also survives later merge
  commits, so it is always installation metadata for app comparisons.
  One newest-first history scan classifies every changed path. The original
  implementation ran ``git log -1`` once per file, which made opening Sources
  scale linearly with the size of an installed app's adaptation commit.
  """
  wanted = set(paths)
  managed = {path for path in wanted if path == ".gitignore"}
  if not wanted:
    return managed
  proc = _git(
    # Prefix each commit header with an extra NUL. Empty path names are not
    # valid in Git, so that boundary cannot collide with an owner-controlled
    # filename (unlike a printable subject marker).
    repo, "log", "-z", "--format=%x00%s", "--name-only", "--no-renames",
    f"{left}..{right}", "--",
  )
  if proc.returncode != 0:
    return managed
  subject = ""
  seen: set[str] = set()
  expect_subject = False
  first_path = False
  for token in proc.stdout.split("\0"):
    if expect_subject:
      subject = token.casefold()
      expect_subject = False
      first_path = True
      continue
    if not token:
      expect_subject = True
      continue
    # Git separates the pretty header from the first --name-only path with
    # one newline even in -z mode. Remove exactly that separator so a real
    # filename beginning with a newline remains intact.
    path = token.removeprefix("\n") if first_path else token
    first_path = False
    if not path or path not in wanted or path in seen:
      continue
    seen.add(path)
    if subject.startswith("install:") or subject.startswith("install "):
      managed.add(path)
  return managed


def _diff_inventory(
  repo: Path,
  left: str,
  right: str,
  *,
  classify_install: bool = False,
  env: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], set[str]]:
  """Count endpoint differences and retain their complete managed path set."""
  proc = _git(repo, "diff", "--numstat", "--no-renames", left, right, "--", env=env)
  if proc.returncode != 0:
    return {
      "available": False, "files": 0, "insertions": 0, "deletions": 0,
      "binary_files": 0, "authored_files": 0, "managed_files": 0,
      "authored_insertions": 0, "authored_deletions": 0,
      "managed_insertions": 0, "managed_deletions": 0,
      "paths": [], "truncated": False,
    }, set()
  files = insertions = deletions = binaries = 0
  authored_files = managed_files = 0
  authored_insertions = authored_deletions = 0
  managed_insertions = managed_deletions = 0
  all_paths: list[dict[str, Any]] = []
  for line in proc.stdout.splitlines():
    parts = line.split("\t", 2)
    if len(parts) != 3:
      continue
    add_raw, del_raw, path = parts
    files += 1
    binary = add_raw == "-" or del_raw == "-"
    if binary:
      binaries += 1
      add = delete = None
    else:
      try:
        add, delete = int(add_raw), int(del_raw)
      except ValueError:
        add = delete = 0
      insertions += add
      deletions += delete
    all_paths.append({
      "path": path, "insertions": add, "deletions": delete,
      "binary": binary,
    })
  managed_paths = (
    _install_managed_paths(
      repo, left, right, [item["path"] for item in all_paths],
    )
    if classify_install else set()
  )
  for item in all_paths:
    managed = item["path"] in managed_paths
    add, delete = item["insertions"], item["deletions"]
    if managed:
      managed_files += 1
      managed_insertions += add or 0
      managed_deletions += delete or 0
    else:
      authored_files += 1
      authored_insertions += add or 0
      authored_deletions += delete or 0
    item["group"] = "managed" if managed else "authored"
  # Owner-authored paths are the decision-bearing part of the comparison, so
  # keep them visible before install-managed adaptations when the preview caps.
  all_paths.sort(key=lambda item: (item["group"] == "managed", item["path"]))
  paths = all_paths[:_PATH_PREVIEW]
  return {
    "available": True,
    "files": files,
    "insertions": insertions,
    "deletions": deletions,
    "binary_files": binaries,
    "authored_files": authored_files,
    "managed_files": managed_files,
    "authored_insertions": authored_insertions,
    "authored_deletions": authored_deletions,
    "managed_insertions": managed_insertions,
    "managed_deletions": managed_deletions,
    "paths": paths,
    "truncated": files > len(paths),
  }, managed_paths


def _diff_summary(
  repo: Path,
  left: str,
  right: str,
  *,
  classify_install: bool = False,
) -> dict[str, Any]:
  """Return the bounded, source-free endpoint comparison."""
  summary, _managed_paths = _diff_inventory(
    repo, left, right, classify_install=classify_install,
  )
  return summary


def source_commits(values: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
  """Keep only distinct full commit ids, bounded, in caller order."""
  result: list[str] = []
  for value in values or ():
    sha = str(value or "").strip().lower()
    if _COMMIT_SHA.match(sha) and sha not in result:
      result.append(sha)
    if len(result) == _SINCE_LIMIT:
      break
  return tuple(result)


def _known_commits(repo: Path, since: tuple[str, ...]) -> tuple[str, ...]:
  """The commits this repository has, in order.

  Most recorded sources belong to other projects, so they are checked with a
  single batch query instead of one process per commit.
  """
  if not since:
    return ()
  check = _git(
    repo, "cat-file", "--batch-check=%(objecttype)",
    stdin="".join(f"{sha}^{{commit}}\n" for sha in since),
  )
  if check.returncode != 0:
    return ()
  return tuple(
    sha for sha, kind in zip(since, check.stdout.splitlines())
    if kind == "commit"
  )


def _local_paths_changed_since(
  repo: Path, local: str, known: tuple[str, ...], paths: list[str],
) -> dict[str, list[str]]:
  """Name which local-only paths differ between each source commit and now.

  A proposal staged from an earlier live source still covers a path whose
  bytes are unchanged since then. Platform updates rewrite the live history,
  so this compares trees rather than requiring ancestry. Commits this
  repository does not have are omitted (`_known_commits`), which callers must
  treat as "not proven covered".
  """
  wanted = set(paths)
  result: dict[str, list[str]] = {}
  for sha in known if wanted else ():
    proc = _git(repo, "diff", "--no-renames", "--name-only", "-z", sha, local)
    if proc.returncode != 0:
      continue
    result[sha] = sorted(set(proc.stdout.split("\0")) & wanted)
  return result


def _reconciliation_summary(
  repo: Path,
  local: str,
  upstream: str,
  *,
  managed_paths: set[str] | None = None,
  known: tuple[str, ...] = (),
) -> dict[str, Any]:
  """Bound the shared semantic receipt for Contribute's read-only source map."""
  empty = {
    "available": False,
    "proven_present": [],
    "proven_present_count": 0,
    "local_only_paths": [],
    "local_only_count": 0,
    "new_upstream_paths": [],
    "new_upstream_count": 0,
    "compatible_paths": [],
    "compatible_count": 0,
    "unresolved_conflict_paths": [],
    "unresolved_conflict_count": 0,
    "local_changed_since": {},
    "truncated": False,
  }
  try:
    receipt = app_git.preview_reconciliation(repo, local, upstream)
    endpoint_paths = app_git.endpoint_diff_paths(repo, upstream, local)
  except (OSError, subprocess.SubprocessError, RuntimeError):
    return empty
  if endpoint_paths is None:
    return empty

  managed = managed_paths or set()

  def source_paths(values: tuple[str, ...]) -> list[str]:
    # A path that finished byte-identical on both endpoints is not remaining
    # local or incoming work, even if both histories independently touched it.
    return sorted(set(values) & endpoint_paths - managed)

  proven = list(receipt.proven_present)
  local_paths = source_paths(receipt.local_only_paths)
  upstream_paths = source_paths(receipt.new_upstream_paths)
  compatible_paths = source_paths(receipt.compatible_paths)
  conflict_paths = source_paths(receipt.unresolved_conflict_paths)
  truncated = any(
    len(values) > _PATH_PREVIEW
    for values in (
      proven, local_paths, upstream_paths, compatible_paths, conflict_paths,
    )
  )
  return {
    "available": True,
    "proven_present": proven[:_PATH_PREVIEW],
    "proven_present_count": len(proven),
    "local_only_paths": local_paths[:_PATH_PREVIEW],
    "local_only_count": len(local_paths),
    "new_upstream_paths": upstream_paths[:_PATH_PREVIEW],
    "new_upstream_count": len(upstream_paths),
    "compatible_paths": compatible_paths[:_PATH_PREVIEW],
    "compatible_count": len(compatible_paths),
    "unresolved_conflict_paths": conflict_paths[:_PATH_PREVIEW],
    "unresolved_conflict_count": len(conflict_paths),
    "local_changed_since": _local_paths_changed_since(
      repo, local, known, local_paths[:_PATH_PREVIEW],
    ),
    "truncated": truncated,
  }


def _comparison_counts(repo: Path, left: str, right: str) -> tuple[int | None, int | None]:
  proc = _git(repo, "rev-list", "--left-right", "--count", f"{left}...{right}")
  parts = proc.stdout.split()
  if proc.returncode == 0 and len(parts) == 2:
    try:
      behind, ahead = int(parts[0]), int(parts[1])
      return ahead, behind
    except ValueError:
      pass
  return None, None


def _remote_default_ref(repo: Path, remote: str) -> str | None:
  symbolic = _git(
    repo, "symbolic-ref", "--quiet", "--short",
    f"refs/remotes/{remote}/HEAD",
  )
  value = symbolic.stdout.strip()
  if symbolic.returncode == 0 and value and _rev(repo, value):
    return value
  for branch in ("main", "master"):
    candidate = f"{remote}/{branch}"
    if _rev(repo, candidate):
      return candidate
  return None


def _remote_topology(
  repo: Path,
  origin_repo: str | None,
  *,
  compare_local: bool = True,
  classify_install: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """Return sanitized, last-fetched origin/fork positions.

  Installed app checkouts are release projections: their editable tree may
  intentionally omit the shared repository's source modules, tests, docs, and
  build inputs.  Comparing that projected checkout directly with
  ``origin/main`` turns packaging omissions into apparent owner deletions and
  produces meaningless ancestry counts when the installer history is
  synthetic.  App-local work already has the authoritative ``upstream``
  comparison at the project level, so callers disable the local/origin
  comparison while retaining origin identity and fork topology.
  """
  origin_ref = _remote_default_ref(repo, "origin")
  origin_sha = _rev(repo, origin_ref) if origin_ref else None
  origin: dict[str, Any] = {
    "repo": origin_repo,
    "ref": origin_ref,
    "sha": origin_sha,
    "local_ahead": None,
    "local_behind": None,
    "local_tree": None,
  }
  if compare_local and origin_ref and _rev(repo, "HEAD"):
    local_ahead, local_behind = _comparison_counts(repo, origin_ref, "HEAD")
    origin.update({
      "local_ahead": local_ahead,
      "local_behind": local_behind,
      "local_tree": _diff_summary(
        repo, origin_ref, "HEAD", classify_install=classify_install,
      ),
    })
  names = _git(repo, "remote").stdout.splitlines()
  forks: list[dict[str, Any]] = []
  for name in names:
    if name == "origin":
      continue
    remote_url = _git(repo, "remote", "get-url", name)
    fork_repo = _canonical_repo(remote_url.stdout.strip()) if remote_url.returncode == 0 else None
    if not fork_repo or fork_repo.casefold() == (origin_repo or "").casefold():
      continue
    fork_ref = _remote_default_ref(repo, name)
    fork_sha = _rev(repo, fork_ref) if fork_ref else None
    ahead = behind = None
    tree = None
    if origin_ref and fork_ref:
      ahead, behind = _comparison_counts(repo, origin_ref, fork_ref)
      tree = _diff_summary(repo, origin_ref, fork_ref)
    forks.append({
      "repo": fork_repo,
      "ref": fork_ref,
      "sha": fork_sha,
      "ahead": ahead,
      "behind": behind,
      "tree": tree,
    })
  forks.sort(key=lambda item: item["repo"].casefold())
  return origin, forks


def _working_summary(repo: Path) -> dict[str, Any]:
  """Parse porcelain status into staged/unstaged/untracked/conflict groups."""
  proc = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
  if proc.returncode != 0:
    return {
      "available": False, "files": 0, "staged": 0, "unstaged": 0,
      "untracked": 0, "conflicts": 0, "paths": [], "truncated": False,
    }
  records = [item for item in proc.stdout.split("\0") if item]
  files = staged = unstaged = untracked = conflicts = 0
  paths: list[dict[str, str]] = []
  conflict_codes = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
  i = 0
  while i < len(records):
    record = records[i]
    if len(record) < 3:
      i += 1
      continue
    code, path = record[:2], record[3:]
    files += 1
    if code == "??":
      untracked += 1
      group = "untracked"
    elif code in conflict_codes:
      conflicts += 1
      group = "conflict"
    else:
      has_staged = code[0] not in " ?"
      has_unstaged = code[1] not in " "
      staged += int(has_staged)
      unstaged += int(has_unstaged)
      group = "staged" if has_staged and not has_unstaged else "unstaged"
    if len(paths) < _PATH_PREVIEW:
      paths.append({"path": path, "status": code, "group": group})
    # In -z porcelain, rename/copy records carry the old path as the next item.
    if code[0] in "RC" and i + 1 < len(records):
      i += 1
    i += 1
  merge_active = _rev(repo, "MERGE_HEAD") is not None
  return {
    "available": True,
    "files": files,
    "staged": staged,
    "unstaged": unstaged,
    "untracked": untracked,
    "conflicts": conflicts,
    "merge_active": merge_active,
    "paths": paths,
    "truncated": files > len(paths),
  }


def _bounded_diff(
  repo: Path, *args: str, limit: int = _DIFF_PREVIEW_BYTES,
  env: Mapping[str, str] | None = None,
) -> tuple[bytes, bool]:
  """Return bounded Git diff bytes without buffering an unbounded patch."""
  command = [
    "git", "-C", str(repo), "diff", "--no-ext-diff", "--no-color",
    "--binary", "--full-index", "--no-renames",
    "--src-prefix=a/", "--dst-prefix=b/", *args,
  ]
  try:
    process = subprocess.Popen(
      command,
      stdout=subprocess.PIPE,
      stderr=subprocess.DEVNULL,
      env=_git_env(repo, env),
    )
  except OSError:
    return b"", False
  assert process.stdout is not None
  try:
    output = process.stdout.read(limit + 1)
    truncated = len(output) > limit
    if truncated:
      output = output[:limit]
      process.terminate()
    try:
      process.wait(timeout=_GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
      process.kill()
      process.wait()
      truncated = True
    return output, truncated
  finally:
    process.stdout.close()


@dataclass(frozen=True)
class WorkingTreeSnapshot:
  """The working tree frozen as one Git tree; see ``working_tree_snapshot``."""

  repo: Path
  tree: str
  env: Mapping[str, str]
  # Nested Git checkouts with no commit yet, which Git cannot stage: the
  # snapshot leaves them out and names them, rather than failing.
  left_out: tuple[str, ...] = ()

  @property
  def index(self) -> Path:
    """The private index the tree was written from; it is removed on exit."""
    return Path(self.env["GIT_INDEX_FILE"])

  def inventory(self, left: str) -> dict[str, Any]:
    """``left`` against the snapshot, in ``_diff_inventory``'s bounded shape."""
    return _diff_inventory(self.repo, left, self.tree, env=self.env)[0]

  def diff(self, left: str) -> tuple[str, bool]:
    """The bounded unified diff from ``left`` to the snapshot, and whether it
    was cut short."""
    patch, truncated = _bounded_diff(self.repo, left, self.tree, env=self.env)
    return patch.decode("utf-8", errors="replace"), truncated


@contextmanager
def working_tree_snapshot(
  repo: Path, *, objects_into: Path | None = None,
) -> Iterator[WorkingTreeSnapshot | None]:
  """Freeze the working tree, staged, unstaged and untracked files included, as
  one Git tree, or None when Git cannot read it.

  A tree never changes, so every count, path and patch read from one snapshot
  describes the same files, and its id changes whenever any of them does.
  Ignored files stay out by Git's own policy. Git writes the new objects to a
  private store layered over the repository's and removed on exit, and stages
  them in a copy of the index (whose stat cache spares hashing unchanged
  files), so reading never writes into the repository: the private index is
  written whole, never split into a shared index in the Git directory, and
  no file system monitor is started for it.

  The copy keeps the index's own timestamp. Git reads a file again, rather
  than trusting its recorded size and time, when the file is as new as the
  index ("racily clean"); a copy stamped later would hide a same-size rewrite
  made in the index's tick, and the tree would name bytes no longer on disk.

  ``objects_into`` keeps the new objects in that store instead (the
  repository's own, or an ``app_git.quarantined_objects`` store), for a
  caller that goes on to use the tree.

  A nested checkout with no commit yet cannot be staged; it is left out and
  named in ``left_out`` so the rest of the tree is still read.
  """
  located = _git(repo, "rev-parse", "--git-path", "index", "--git-path", "objects")
  paths = located.stdout.splitlines()
  if located.returncode != 0 or len(paths) != 2:
    yield None
    return
  index, objects = (repo / path for path in paths)
  with tempfile.TemporaryDirectory(prefix="mobius-tree-") as scratch:
    private_index = Path(scratch, "index")
    if index.is_file():
      shutil.copy2(index, private_index)
    env = {"GIT_INDEX_FILE": str(private_index)}
    if objects_into is None:
      objects_into = Path(scratch, "objects")
      objects_into.mkdir()
    if objects_into.resolve() != objects.resolve():
      env["GIT_OBJECT_DIRECTORY"] = str(objects_into)
      env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(objects.resolve())
    private = ("-c", "core.splitIndex=false", "-c", "core.fsmonitor=false")
    left_out: tuple[str, ...] = ()
    staged = _git(repo, *private, "add", "--all", "--", ".", env=env)
    if staged.returncode != 0:
      left_out = _nested_without_commit(repo, env)
      if left_out:
        excluded = [f":(exclude,literal){path}" for path in left_out]
        staged = _git(repo, *private, "add", "--all", "--", ".", *excluded, env=env)
    written = _git(repo, *private, "write-tree", env=env) if staged.returncode == 0 else staged
    tree = written.stdout.strip()
    yield (
      WorkingTreeSnapshot(repo, tree, env, left_out)
      if written.returncode == 0 and _COMMIT_SHA.fullmatch(tree) else None
    )


def _nested_without_commit(repo: Path, env: Mapping[str, str]) -> tuple[str, ...]:
  """Untracked nested Git checkouts whose HEAD names no commit yet.

  Git lists an untracked nested checkout as its directory, with a trailing
  slash, and stages one only as a link to its current commit."""
  proc = _git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--", env=env)
  if proc.returncode != 0:
    return ()
  nested = (path for path in proc.stdout.split("\0") if path.endswith("/"))
  return tuple(
    path for path in nested
    if _git(repo / path, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").returncode != 0
  )


def _untracked_paths(repo: Path) -> list[str]:
  proc = _git(
    repo, "ls-files", "--others", "--exclude-standard", "-z", "--",
  )
  if proc.returncode != 0:
    return []
  return [path for path in proc.stdout.split("\0") if path]


def build_project_diff(
  repo: Path,
  project: dict[str, Any],
  *,
  expected_head: str,
  expected_comparison: str | None,
) -> dict[str, Any]:
  """Build one bounded working-tree preview for an inspected project.

  The project key chooses the repository at the route boundary; callers never
  provide a path or ref. ``expected_head`` and ``expected_comparison`` bind the
  preview to both accepted endpoints from the source-map row, while ordinary
  working edits are intentionally read at preview time. Ignored files stay
  excluded by Git's own repository policy.
  """
  head = project.get("head_sha")
  if not isinstance(head, str) or not head:
    raise ValueError("Source is not available for diff review.")
  comparison_ref = project.get("comparison_ref") or project.get("base_ref")
  comparison_sha = project.get("comparison_sha") or project.get("base_sha")
  if head != expected_head or comparison_sha != expected_comparison:
    raise RuntimeError("source_snapshot_changed")
  left = comparison_ref if isinstance(comparison_ref, str) and comparison_ref else _EMPTY_TREE_SHA

  managed_paths: set[str] = set()
  if project.get("kind") == "app":
    # Installed app trees deliberately carry installer adaptations that are
    # useful for runtime but not owner-authored review. Recompute the complete
    # managed set here rather than trusting the status response's capped path
    # preview; one explicit diff open can afford the bounded extra inventory.
    _summary, managed_paths = _diff_inventory(
      repo, left, "HEAD", classify_install=True,
    )
    managed_paths.add(".gitignore")
  pathspec = ["."] + [
    f":(exclude,literal){path}" for path in sorted(managed_paths)
  ]

  patch, truncated = _bounded_diff(
    repo, left, "--", *pathspec, limit=_DIFF_PREVIEW_BYTES,
  )
  remaining = max(0, _DIFF_PREVIEW_BYTES - len(patch))
  for path in _untracked_paths(repo):
    if path in managed_paths:
      continue
    if remaining <= 0:
      truncated = True
      break
    addition, addition_truncated = _bounded_diff(
      repo, "--no-index", "--", "/dev/null", path, limit=remaining,
    )
    if patch and addition and not patch.endswith(b"\n"):
      patch += b"\n"
      remaining -= 1
    patch += addition
    remaining = max(0, _DIFF_PREVIEW_BYTES - len(patch))
    truncated = truncated or addition_truncated
    if addition_truncated:
      break

  return {
    "schema": 1,
    "project": project.get("key"),
    "head_sha": head,
    "comparison_sha": comparison_sha,
    "diff": patch.decode("utf-8", errors="replace"),
    "diff_truncated": truncated,
  }


def _base_ref(kind: str) -> str:
  """The update source a project is compared with."""
  return "origin/main" if kind == "platform" else "upstream"


@dataclass(frozen=True)
class _KeptComparison:
  position: tuple[Any, ...]
  kept_at: float
  facts: dict[str, Any]


# The last committed comparison of each repository. Working-tree edits are never
# in it, so it is reused exactly while no ref it reads, HEAD or remote moved.
_kept_comparisons: dict[Path, _KeptComparison] = {}
# What the position cannot see (edited attributes) is asked again after this long.
_KEEP_SECONDS = 86_400
# The refs a comparison reads. Other local branches are left out: agents create
# them all day, and none of them changes the answer.
_COMPARED_REFS = (
  "refs/heads/main", "refs/heads/upstream", "refs/remotes", "refs/mobius",
)


def _position(repo: Path) -> tuple[str, ...] | None:
  """Everything a comparison of commits depends on, or None when Git cannot say."""
  answers = [
    _git(
      repo, "for-each-ref", "--format=%(refname) %(objectname) %(symref)",
      *_COMPARED_REFS,
    ),
    _git(
      repo, "rev-parse", "--git-path", "shallow",
      "HEAD", "--symbolic-full-name", "HEAD",
    ),
    _git(repo, "config", "--local", "--list"),
  ]
  if any(answer.returncode != 0 for answer in answers):
    return None
  # Deepening a shallow clone adds history without moving a ref.
  shallow = repo / answers[1].stdout.splitlines()[0]
  try:
    boundary = shallow.read_text(encoding="utf-8")
  except FileNotFoundError:
    boundary = ""
  except OSError:
    return None
  return (*(answer.stdout for answer in answers), boundary)


def _committed_status(
  repo: Path, *, kind: str, manifest_url: str | None, since: tuple[str, ...],
) -> dict[str, Any]:
  """The project's committed facts, compared again only after something moved."""
  known = _known_commits(repo, since)
  refs = _position(repo)
  position = refs and (refs, kind, manifest_url, known)
  kept = _kept_comparisons.get(repo)
  if (
    position and kept and kept.position == position
    and time.monotonic() - kept.kept_at < _KEEP_SECONDS
  ):
    return kept.facts
  started = time.monotonic()
  facts = _compare_commits(
    repo, kind=kind, manifest_url=manifest_url, known=known,
  )
  # An answer Git could not complete is not kept: the next read asks again. One
  # that took as long as a single command may take could hide one Git gave up on.
  whole = (
    time.monotonic() - started < _GIT_TIMEOUT
    and (facts.get("tree") or {}).get("available")
    and (facts.get("reconciliation") or {}).get("available")
  )
  if position and whole:
    _kept_comparisons[repo] = _KeptComparison(position, time.monotonic(), facts)
  return facts


def _compare_commits(
  repo: Path, *, kind: str, manifest_url: str | None, known: tuple[str, ...],
) -> dict[str, Any]:
  """Compare HEAD with the update source and the last-fetched remotes."""
  base_ref = _base_ref(kind)
  branch_proc = _git(repo, "branch", "--show-current")
  branch = branch_proc.stdout.strip() or None
  head = _rev(repo, "HEAD")
  base = _rev(repo, base_ref)
  origin_proc = _git(repo, "remote", "get-url", "origin")
  origin_url = origin_proc.stdout.strip() if origin_proc.returncode == 0 else None
  canonical_repo = _PLATFORM_REPO if kind == "platform" else (
    _canonical_repo(origin_url) or _canonical_repo(manifest_url)
  )
  origin, forks = _remote_topology(
    repo,
    canonical_repo,
    compare_local=(kind == "platform"),
    classify_install=(kind == "app"),
  )
  if kind == "app" and origin.get("ref"):
    # Installer-owned ``upstream`` remains the update baseline, but a landed
    # contribution can reach the last-fetched canonical branch before an app
    # update advances that marker. Exact tree equality is a projection-safe
    # witness: unlike an ordinary origin diff, it cannot turn omitted package
    # files into apparent owner deletions.
    origin["head_tree_matches_origin"] = app_git.ref_trees_equal(
      repo, origin["ref"], "HEAD",
    )
  facts: dict[str, Any] = {
    "canonical_repo": canonical_repo,
    "origin": origin,
    "forks": forks,
    "available": bool(head),
    "branch": branch,
    "detached": bool(head and not branch),
    "head_sha": head,
    "base_sha": base,
    "has_update_source": bool(base),
  }
  if not head or not base:
    return facts

  ahead, behind = _comparison_counts(repo, base_ref, "HEAD")
  comparison_ref = (
    origin["ref"]
    if kind == "app" and origin.get("head_tree_matches_origin")
    else base_ref
  )
  comparison_sha = _rev(repo, comparison_ref)
  if kind == "platform" and origin["ref"] == comparison_ref and origin["local_tree"]:
    # The remote topology has just made this same comparison.
    tree, managed_paths = origin["local_tree"], set()
  else:
    tree, managed_paths = _diff_inventory(
      repo, comparison_ref, "HEAD", classify_install=(kind == "app"),
    )
  reconciliation = _reconciliation_summary(
    repo,
    "HEAD",
    comparison_ref,
    managed_paths=managed_paths,
    known=known,
  )
  return facts | {
    "behind": behind,
    "ahead": ahead,
    "comparison_ref": comparison_ref,
    "comparison_sha": comparison_sha,
    "tree": tree,
    "reconciliation": reconciliation,
  }


def _source_state(
  working: dict[str, Any], tree: dict[str, Any],
  reconciliation: dict[str, Any], behind: int | None,
) -> str:
  """Name where the project stands, from its edits and its committed facts."""
  has_working = bool(working.get("files"))
  semantic = reconciliation.get("available")
  has_conflict = bool(
    working.get("conflicts")
    or working.get("merge_active")
    or (
      semantic
      and reconciliation.get("unresolved_conflict_count")
    )
  )
  has_local = bool(
    (
      reconciliation.get("local_only_count")
      or reconciliation.get("compatible_count")
      or reconciliation.get("unresolved_conflict_count")
    )
    if semantic else tree.get("authored_files", tree.get("files"))
  )
  has_incoming = bool(
    (
      reconciliation.get("new_upstream_count")
      or reconciliation.get("compatible_count")
      or reconciliation.get("unresolved_conflict_count")
    )
    if semantic else behind
  )
  has_managed = bool(tree.get("managed_files"))
  if has_conflict:
    return "conflict"
  if has_working:
    return "working"
  if has_incoming and has_local:
    return "diverged"
  if has_incoming:
    return "incoming"
  if has_local:
    return "customized"
  return "adapted" if has_managed else "aligned"


def _project_status(
  *, repo: Path, kind: str, key: str, name: str, slug: str | None,
  version: str | None, manifest_url: str | None,
  since: tuple[str, ...] = (),
) -> dict[str, Any]:
  response: dict[str, Any] = {
    "key": key,
    "kind": kind,
    "name": name,
    "slug": slug,
    "version": version,
    "available": False,
    "canonical_repo": _PLATFORM_REPO if kind == "platform" else None,
    "origin": None,
    "forks": [],
    "branch": None,
    "head_sha": None,
    "base_ref": _base_ref(kind),
    "base_sha": None,
    "comparison_ref": None,
    "comparison_sha": None,
    "ahead": None,
    "behind": None,
    "tree": None,
    "reconciliation": None,
    "working": None,
    "state": "unavailable",
  }
  if not repo.is_dir() or not (repo / ".git").exists():
    return response

  response.update(_committed_status(
    repo, kind=kind, manifest_url=manifest_url, since=since,
  ))
  working = _working_summary(repo)
  response["working"] = working
  if not response["available"]:
    return response
  if not response["has_update_source"]:
    response["state"] = "local_only"
    return response
  response["state"] = _source_state(
    working, response["tree"], response["reconciliation"], response["behind"],
  )
  return response


def build_platform_status(since: tuple[str, ...] = ()) -> dict[str, Any]:
  """Inspect the live platform clone against its last-fetched origin/main."""
  settings = get_settings()
  data_dir = Path(settings.data_dir).resolve()
  return _project_status(
    repo=data_dir / "platform",
    kind="platform", key="platform", name="Möbius", slug=None,
    version=None, manifest_url=None, since=since,
  )


def build_app_status(
  app: dict[str, Any], since: tuple[str, ...] = (),
) -> dict[str, Any] | None:
  """Inspect one validated live app source row; invalid paths are excluded."""
  settings = get_settings()
  app_root = Path(settings.data_dir).resolve() / "apps"
  raw_source = app.get("source_dir")
  if not isinstance(raw_source, str) or not raw_source:
    return None
  try:
    raw_path = Path(raw_source)
    if raw_path.is_symlink():
      return None
    source_dir = raw_path.resolve()
    if source_dir.parent != app_root or source_dir.name.isdigit():
      return None
  except (OSError, RuntimeError, ValueError):
    # A corrupt DB path must not turn this narrow metadata surface into an
    # arbitrary filesystem probe.
    return None
  repository_manifest_url = (
    app.get("manifest_url") or app.get("published_manifest_url")
  )
  return _project_status(
    repo=source_dir,
    kind="app",
    key=f"app:{app.get('id')}",
    name=str(app.get("name") or app.get("slug") or "Unnamed app"),
    slug=str(app.get("slug") or "") or None,
    version=str(app.get("version") or "") or None,
    manifest_url=(
      str(repository_manifest_url) if repository_manifest_url else None
    ),
    since=since,
  )
