#!/usr/bin/env python3
"""Say whether a platform commit (or the committed state of paths) is live.

Read-only. It asks the running server for the source it serves
(``GET /api/version``: ``serving_source``, ``served_sha`` and the frontend
freshness fields), groups the changed paths by how they activate, and reports
for each group whether the running installation already has them:

* restart-loaded (backend Python, ``skill/core.md``, seed skills, ...): live
  only when the served tree contains the change; otherwise a server restart
  is still needed (or, if the checkout itself lacks it, restoring the commit).
* frontend build inputs: rebuilt automatically from the checkout; the served
  bundle's freshness comes from ``/api/version``.
* read on use (``scripts/``, docs, tests): live once the checkout has them.
* image or host work: neither a restart nor a rebuild of the shell activates
  them, and this check cannot see whether it happened, so it is reported as
  not checked. The boot modules the image runs from its baked copy appear
  both here and as restart-loaded, for their served import.

Platform updates rebase local commits, so a hash alone proves nothing: the
containment check is ``platform_restart.served_tree_divergence``, which counts
rebased and upstreamed copies as present when their patch or path contents
match. Path grouping is ``platform_activation.classify_activation``.

  python3 backend/scripts/is_it_live.py <commit>
  python3 backend/scripts/is_it_live.py --paths backend/app/main.py scripts/x.sh
  python3 backend/scripts/is_it_live.py <commit> --json

Exit status: 0 when everything named is live, 3 when some activation is still
pending (or could not be verified), 4 when everything checked is live but some
image or host work is not checked, 2 on a usage or lookup error.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
import sys
from pathlib import Path

_APP_IMPORT_ROOT = str(Path(__file__).resolve().parent.parent)
if _APP_IMPORT_ROOT not in sys.path:
  sys.path.insert(0, _APP_IMPORT_ROOT)

from app import platform_activation, platform_restart, platform_update  # noqa: E402

EXIT_LIVE = 0
EXIT_ERROR = 2
EXIT_PENDING = 3
EXIT_NOT_CHECKED = 4

RESTART = "restart_loaded"
FRONTEND = "frontend_rebuild"
READ_ON_USE = "read_on_use"
OTHER = "image_or_host"


def activation_groups(path: str) -> list[tuple[str, str]]:
  """The (group, activation level) pairs one repository path belongs to."""
  level = platform_activation.classify_activation([path])["level"]
  if path in platform_activation.IMAGE_PLATFORM_BOOT_MODULES:
    # The server imports its served copy, which a restart loads; the image
    # boots from its baked copy, which only an image replacement updates.
    return [(RESTART, platform_activation.ActivationLevel.SERVER_RESTART.value), (OTHER, level)]
  if level == platform_activation.ActivationLevel.SERVER_RESTART.value:
    return [(RESTART, level)]
  if level == platform_activation.ActivationLevel.LIVE.value:
    return [(FRONTEND if path.startswith("frontend/") else READ_ON_USE, level)]
  return [(OTHER, level)]


@contextlib.contextmanager
def _platform_repo(repo: Path):
  """served_tree_divergence reads the module-level repository; point it here."""
  previous = platform_update.PLATFORM_REPO
  platform_update.PLATFORM_REPO = repo
  try:
    yield
  finally:
    platform_update.PLATFORM_REPO = previous


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
  return platform_update._git(*args, repo=repo, check=False, timeout=30)


def _resolve(repo: Path, rev: str) -> str:
  proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
  sha = proc.stdout.strip()
  if proc.returncode != 0 or not sha:
    raise LookupError(f"{rev!r} is not a commit in {repo}")
  return sha


def _commit_paths(repo: Path, sha: str) -> list[str]:
  proc = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r",
              "--no-renames", "--root", "-m", "--first-parent", sha)
  if proc.returncode != 0:
    raise LookupError(proc.stderr.strip() or f"cannot list paths of {sha}")
  return sorted({line.strip() for line in proc.stdout.splitlines()} - {""})


def _contains(repo_head: str, paths: list[str], source_kind: str | None,
              tree_sha: str | None) -> dict:
  """Containment of ``repo_head``'s changes to ``paths`` in ``tree_sha``."""
  divergence = platform_restart.served_tree_divergence(
    {"committed_head": repo_head, "paths": paths}, source_kind, tree_sha,
  )
  if divergence is None:
    return {"contained": True}
  # None means the comparison itself failed, so neither answer is known.
  contained = None if divergence["status"] == "unverified" else False
  return {"contained": contained, **divergence}


def _uncommitted(repo: Path, paths: list[str]) -> list[str]:
  proc = _git(repo, "status", "--porcelain", "--no-renames", "--", *paths)
  if proc.returncode != 0:
    return []
  return sorted({line[3:].strip() for line in proc.stdout.splitlines() if line.strip()})


def fetch_served_version() -> dict:
  """The running server's ``/api/version`` through the agent's ``mapi``."""
  proc = subprocess.run(["mapi", "/api/version"], capture_output=True,
                        text=True, timeout=30, check=False)
  if proc.returncode != 0:
    raise LookupError(f"mapi /api/version failed: {proc.stderr.strip()[:200]}")
  return json.loads(proc.stdout)


def assess(repo: Path, version: dict, *, commit: str | None = None,
           paths: list[str] | None = None) -> dict:
  """The structured liveness report for one commit or a set of paths."""
  head_sha = _resolve(repo, "HEAD")
  target = _resolve(repo, commit) if commit else head_sha
  wanted = sorted(set(paths)) if paths else _commit_paths(repo, target)
  if not wanted:
    raise LookupError(f"{target[:12]} changes no paths")
  source_kind = version.get("serving_source")
  served_sha = version.get("served_sha")

  grouped: dict[str, list[str]] = {}
  levels: dict[tuple[str, str], str] = {}
  for path in wanted:
    for group, level in activation_groups(path):
      grouped.setdefault(group, []).append(path)
      levels[(group, path)] = level

  groups = []
  for group in (RESTART, FRONTEND, READ_ON_USE, OTHER):
    members = grouped.get(group)
    if not members:
      continue
    with _platform_repo(repo):
      in_checkout = _contains(target, members, "platform", head_sha)
      served = _contains(target, members, source_kind, served_sha) if group == RESTART else None
    entry = {"group": group, "paths": members,
             "levels": sorted({levels[(group, p)] for p in members}),
             "in_checkout": in_checkout,
             "uncommitted_edits": _uncommitted(repo, members)}
    if group == RESTART:
      entry["served"] = served
      if served["contained"]:
        entry["state"], entry["action"] = "live", "none"
      elif served["contained"] is None or in_checkout["contained"] is None:
        entry["state"] = "unverified"
        entry["action"] = "inspect the running source by hand; see the advisory"
      elif not in_checkout["contained"]:
        entry["state"] = "missing_from_checkout"
        entry["action"] = ("restore the commit in /data/platform first; the "
                           "checkout itself lacks it, so a restart would not load it")
      else:
        entry["state"], entry["action"] = "pending", "server restart"
    elif in_checkout["contained"] is None:
      entry["state"] = "unverified"
      entry["action"] = "inspect the checkout by hand; see the advisory"
    elif not in_checkout["contained"]:
      entry["state"] = "missing_from_checkout"
      entry["action"] = "restore the commit in /data/platform first"
    elif group == FRONTEND:
      building = bool(version.get("frontend_building"))
      stale = bool(version.get("frontend_stale"))
      entry["served_frontend"] = {
        key: version.get(key) for key in (
          "served_frontend", "frontend_source", "frontend_stale",
          "frontend_stale_reason", "frontend_building", "frontend_build_error")
      }
      if not stale and not building and version.get("frontend_source") == "platform":
        entry["state"], entry["action"] = "live", "none"
      else:
        entry["state"] = "pending"
        entry["action"] = (
          "none: the watcher rebuilds the shell automatically; if it stays stale "
          "or shows a build error, touch a changed frontend file or fix the error")
    elif group == READ_ON_USE:
      entry["state"] = "live"
      entry["action"] = "none: read on its next use (an agent that already read it keeps the old text)"
    else:
      entry["state"] = "not_checked"
      entry["action"] = ("verify by hand: image or host work (" + ", ".join(entry["levels"])
                         + ") is active only after that replacement or host step; "
                         "a server restart does not activate it")
    groups.append(entry)

  live = all(entry["state"] == "live" for entry in groups)
  checked_live = all(entry["state"] in ("live", "not_checked") for entry in groups)
  return {"target": target, "checkout_head": head_sha,
          "serving_source": source_kind, "served_sha": served_sha,
          "live": live, "checked_live": checked_live, "groups": groups}


_LABELS = {RESTART: "Restart-loaded (backend)", FRONTEND: "Frontend (rebuilds automatically)",
           READ_ON_USE: "Read on use (scripts, docs, tests)",
           OTHER: "Image or host"}


def render(report: dict) -> str:
  served = report["served_sha"] or "unknown"
  lines = [f"Target {report['target'][:12]}; checkout HEAD {report['checkout_head'][:12]}; "
           f"server serves {report['serving_source']} {served[:12]}",
           "LIVE: everything named is active." if report["live"]
           else "LIVE AS FAR AS CHECKED: image or host work below is not checked."
           if report["checked_live"]
           else "NOT FULLY LIVE: see the pending groups below."]
  for entry in report["groups"]:
    lines.append(f"- {_LABELS[entry['group']]}: {entry['state']} -> {entry['action']}")
    for path in entry["paths"]:
      lines.append(f"    {path}")
    for key in ("served", "in_checkout"):
      detail = entry.get(key) or {}
      if detail.get("advisory"):
        lines.append(f"    {key}: {detail['advisory']}")
    if entry["uncommitted_edits"]:
      lines.append("    uncommitted edits on disk (not covered by this check): "
                   + ", ".join(entry["uncommitted_edits"]))
  return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  parser.add_argument("commit", nargs="?", help="commit to check (default: HEAD with --paths)")
  parser.add_argument("--paths", nargs="+", help="check these paths' committed state instead of a commit's paths")
  parser.add_argument("--repo", default=str(platform_update.PLATFORM_REPO))
  parser.add_argument("--version-json", help="read /api/version from this file instead of calling mapi")
  parser.add_argument("--json", action="store_true", help="print the structured report")
  args = parser.parse_args(argv)
  if not args.commit and not args.paths:
    parser.error("name a commit, --paths, or both")
  repo = Path(args.repo)
  try:
    version = (json.loads(Path(args.version_json).read_text(encoding="utf-8"))
               if args.version_json else fetch_served_version())
    report = assess(repo, version, commit=args.commit, paths=args.paths)
  except (LookupError, OSError, ValueError) as exc:
    print(f"is_it_live: {exc}", file=sys.stderr)
    return EXIT_ERROR
  print(json.dumps(report, indent=2, sort_keys=True) if args.json else render(report))
  if report["live"]:
    return EXIT_LIVE
  return EXIT_NOT_CHECKED if report["checked_live"] else EXIT_PENDING


if __name__ == "__main__":
  sys.exit(main())
