#!/usr/bin/env python3
"""Tell newly broken backend tests from ones the base revision already broke.

Runs the given pytest arguments on this checkout through ``scripts/wt-pytest.sh``
(same admission, database and scratch isolation), then reruns only the tests
that failed or errored (by node id; other pytest options are not repeated) on
a temporary detached worktree of ``--base`` through the same runner, and sorts
every failure into:

  newly broken    passes at the base revision
  already broken  fails or errors at the base revision too
  skipped         skipped or xfailed at the base revision
  never ran       absent at the base, not collected, or the base run was
                  refused or ended without a pytest result

with the environment both runs used. The base worktree lives under /tmp, is
created only when the free space covers its checkout plus a reserve, and is
removed afterwards, including on failure or interruption; an interrupted run
stops the runner's whole process group first, so its own cleanup runs too.

  scripts/wt-pytest-compare.py --base upstream -- backend/tests/test_foo.py -q
  scripts/wt-pytest-compare.py --base HEAD~3 --json out.json -- tests/test_bar.py

Exit status: 0 when nothing failed or every failure is already broken at the
base; 1 when any failure is newly broken, skipped or never ran at the base; 75
when the runner's admission or the space check refused a run, on either side
(not now: retry later or run fewer files; a refused base run still prints the
partial report); 2 on a usage or setup error, including a run on this checkout
that ended without a pytest result.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN_DIR = HERE / "pytest-plugins"
SCRATCH_PARENT = "/tmp"
# Kept free beyond the base checkout itself: the base run's own runtime
# (database, tmp_path trees) and every other chat share this disk.
SPACE_RESERVE_BYTES = 256 * 1024 * 1024
BROKEN = ("failed", "error", "collection_error")
LOCK_FILES = ("backend/requirements.lock", "frontend/package-lock.json")

EXIT_CLEAR, EXIT_REGRESSION, EXIT_ERROR, EXIT_REFUSED = 0, 1, 2, 75
# How long an interrupted runner gets to run its own cleanup before SIGKILL.
STOP_GRACE_SECONDS = 30


class Refused(Exception):
  """A run may not start now; exit 75 like the runner's own admission."""


def _git(repo: Path, *args: str, check: bool = True) -> str:
  proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                        text=True, check=False)
  if check and proc.returncode != 0:
    raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()[:300]}")
  return proc.stdout.strip()


def runner_path() -> Path:
  return Path(os.environ.get("MOBIUS_WT_PYTEST") or HERE / "wt-pytest.sh")


def run_suite(checkout: Path, args: list[str], scratch: Path, label: str,
              only: list[str] | None = None) -> dict:
  """One run through the runner from ``checkout``; outcomes keyed by node id."""
  outcomes_file = scratch / f"{label}-outcomes.json"
  log_file = scratch / f"{label}.log"
  env = {**os.environ,
         "PYTEST_PLUGINS": "mobius_test_outcomes",
         "PYTHONPATH": os.pathsep.join(
           filter(None, [str(PLUGIN_DIR), os.environ.get("PYTHONPATH")])),
         "MOBIUS_TEST_OUTCOMES_FILE": str(outcomes_file)}
  env.pop("MOBIUS_TEST_ONLY_NODEIDS_FILE", None)
  if only is not None:
    only_file = scratch / f"{label}-only.json"
    only_file.write_text(json.dumps(sorted(only)), encoding="utf-8")
    env["MOBIUS_TEST_ONLY_NODEIDS_FILE"] = str(only_file)
  with log_file.open("w", encoding="utf-8") as log:
    # Its own session, so an interruption can stop pytest and its workers
    # together; the runner's EXIT trap only runs once its foreground pytest ends.
    proc = subprocess.Popen([str(runner_path()), *args], cwd=checkout, env=env,
                            stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)
    try:
      code = proc.wait()
    except BaseException:
      stop_process_group(proc)
      raise
  text = log_file.read_text(encoding="utf-8", errors="replace")
  # The plugin writes this file whenever pytest finishes its session.
  reached = outcomes_file.exists()
  recorded = {"outcomes": {}, "collected_files": []}
  if reached:
    recorded = json.loads(outcomes_file.read_text(encoding="utf-8"))
  return {"exit_code": code, "reached_pytest": reached, **recorded,
          "runner_notes": [line for line in text.splitlines()
                           if line.startswith("wt-pytest:")],
          "log_tail": text.splitlines()[-15:]}


def stop_process_group(proc: subprocess.Popen) -> None:
  """SIGTERM the runner's process group, then SIGKILL it after a grace period."""
  for sig, timeout in ((signal.SIGTERM, STOP_GRACE_SECONDS), (signal.SIGKILL, None)):
    try:
      os.killpg(proc.pid, sig)
    except ProcessLookupError:
      return
    try:
      proc.wait(timeout=timeout)
      return
    except subprocess.TimeoutExpired:
      continue


def checkout_bytes(repo: Path, rev: str) -> int:
  """Bytes a full checkout of ``rev`` writes (blob sizes; links count as 0)."""
  total = 0
  for line in _git(repo, "ls-tree", "-r", "-l", "--full-tree", rev).splitlines():
    size = line.split(None, 4)[3]
    total += int(size) if size.isdigit() else 0
  return total


def check_space(repo: Path, rev: str) -> dict:
  parent = SCRATCH_PARENT
  need = checkout_bytes(repo, rev)
  free = shutil.disk_usage(parent).free
  facts = {"checkout_bytes": need, "free_bytes": free,
           "reserve_bytes": SPACE_RESERVE_BYTES, "parent": parent}
  if free < need + SPACE_RESERVE_BYTES:
    raise Refused(
      f"only {free // 2**20} MiB free in {parent}; the base checkout needs "
      f"{need // 2**20} MiB plus a {SPACE_RESERVE_BYTES // 2**20} MiB reserve")
  return facts


def add_base_worktree(repo: Path, sha: str, target: Path) -> None:
  # No hooks: a post-checkout hook must not run against a throwaway tree.
  _git(repo, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach",
       "--quiet", str(target), sha)


def remove_base_worktree(repo: Path, target: Path) -> None:
  _git(repo, "worktree", "remove", "--force", str(target), check=False)
  if target.exists():
    shutil.rmtree(target, ignore_errors=True)
    _git(repo, "worktree", "prune", check=False)


def classify(failing: dict[str, str], base: dict | None,
             absent_files: set[str], base_reason: str | None) -> dict[str, list]:
  """Sort head failures by what the base revision did with the same test."""
  groups: dict[str, list] = {
    "newly_broken": [], "already_broken": [], "skipped": [], "never_ran": []}
  outcomes = (base or {}).get("outcomes", {})
  collected = set((base or {}).get("collected_files", []))
  for test_id, head_outcome in sorted(failing.items()):
    file_part = test_id.partition("::")[0]
    entry = {"id": test_id, "head": head_outcome}
    base_outcome = outcomes.get(test_id)
    if file_part in absent_files:
      groups["never_ran"].append({**entry, "reason": "test file absent at base"})
    elif base_reason:
      groups["never_ran"].append({**entry, "reason": base_reason})
    elif outcomes.get(file_part) == "collection_error":
      groups["already_broken"].append({**entry, "base": "collection_error"})
    elif base_outcome in BROKEN:
      groups["already_broken"].append({**entry, "base": base_outcome})
    elif base_outcome in ("skipped", "xfailed"):
      groups["skipped"].append({**entry, "base": base_outcome})
    elif base_outcome == "passed":
      groups["newly_broken"].append({**entry, "base": base_outcome})
    elif head_outcome == "collection_error" and file_part in collected:
      groups["newly_broken"].append({**entry, "base": "collected"})
    else:
      groups["never_ran"].append({**entry, "reason": "not collected at base"})
  return groups


def _identical(a: Path, b: Path, rel: str) -> bool | None:
  try:
    return (a / rel).read_bytes() == (b / rel).read_bytes()
  except OSError:
    return None


def compare(repo: Path, base_rev: str, args: list[str]) -> dict:
  head_sha = _git(repo, "rev-parse", "HEAD")
  base_sha = _git(repo, "rev-parse", "--verify", f"{base_rev}^{{commit}}")
  report = {"base": {"rev": base_rev, "sha": base_sha},
            "head": {"sha": head_sha,
                     "dirty": bool(_git(repo, "status", "--porcelain",
                                        "--untracked-files=no"))},
            "environment": {
              "python": platform.python_version(),
              "runner": str(runner_path()),
              "node_drift_opt_in": os.environ.get("MOBIUS_WT_PYTEST_NODE_DRIFT", "0"),
            }}
  scratch = Path(tempfile.mkdtemp(prefix="mobius-wt-compare.", dir=SCRATCH_PARENT))
  base_tree = scratch / "base"
  worktree_added = False
  try:
    head = run_suite(repo, args, scratch, "head")
    report["head"].update(exit_code=head["exit_code"], runner_notes=head["runner_notes"])
    if head["exit_code"] == EXIT_REFUSED:
      raise Refused("the runner refused the run on this checkout (exit 75)")
    if not head["reached_pytest"]:
      raise RuntimeError(
        f"the run on this checkout ended without a pytest result (exit "
        f"{head['exit_code']}); last lines:\n" + "\n".join(head["log_tail"]))
    failing = {k: v for k, v in head["outcomes"].items() if v in BROKEN}
    if not failing:
      report["groups"] = classify({}, None, set(), None)
      if head["exit_code"] not in (0, 5):
        report["head"]["log_tail"] = head["log_tail"]
      return report

    report["environment"]["space"] = check_space(repo, base_sha)
    add_base_worktree(repo, base_sha, base_tree)
    worktree_added = True
    for rel in LOCK_FILES:
      report["environment"][f"same_{Path(rel).name}"] = _identical(repo, base_tree, rel)
    files = sorted({k.partition("::")[0] for k in failing})
    absent = {f for f in files if not (base_tree / "backend" / f).exists()}
    present = [f for f in files if f not in absent]
    base_reason = None
    base = None
    if present:
      # One file that no longer collects at the base must not stop the rest.
      base = run_suite(base_tree, [*present, "-q", "--continue-on-collection-errors"],
                       scratch, "base", only=list(failing))
      report["base"].update(exit_code=base["exit_code"], runner_notes=base["runner_notes"])
      if base["exit_code"] == EXIT_REFUSED:
        base_reason = "base run refused by admission (exit 75)"
      elif not base["reached_pytest"]:
        base_reason = f"base run ended without a pytest result (exit {base['exit_code']})"
        report["base"]["log_tail"] = base["log_tail"]
    report["groups"] = classify(failing, base, absent, base_reason)
    return report
  finally:
    if worktree_added:
      remove_base_worktree(repo, base_tree)
    shutil.rmtree(scratch, ignore_errors=True)


def render(report: dict) -> str:
  env = report["environment"]
  lines = [f"head {report['head']['sha'][:12]}"
           f"{' (uncommitted edits)' if report['head']['dirty'] else ''}"
           f" exit {report['head'].get('exit_code')}; base {report['base']['rev']}"
           f" = {report['base']['sha'][:12]} exit {report['base'].get('exit_code', '-')}",
           f"environment: python {env['python']}, node drift opt-in {env['node_drift_opt_in']}"
           + "".join(f", {k}={v}" for k, v in env.items() if k.startswith("same_"))]
  for side in ("head", "base"):
    lines += [f"  {side}: {note}" for note in report[side].get("runner_notes", [])]
  groups = report["groups"]
  if not any(groups.values()):
    lines.append("No test failed on this checkout.")
  for name in ("newly_broken", "already_broken", "skipped", "never_ran"):
    entries = groups[name]
    lines.append(f"{name.replace('_', ' ')}: {len(entries)}")
    for entry in entries:
      why = entry.get("reason") or f"base {entry['base']}"
      lines.append(f"  {entry['id']} (head {entry['head']}; {why})")
  for side in ("head", "base"):
    if report[side].get("log_tail"):
      lines.append(f"{side} run output (last lines):")
      lines += [f"  {line}" for line in report[side]["log_tail"]]
  return "\n".join(lines)


def exit_status(report: dict) -> int:
  groups = report["groups"]
  if report["base"].get("exit_code") == EXIT_REFUSED:
    return EXIT_REFUSED
  if groups["newly_broken"] or groups["skipped"] or groups["never_ran"]:
    return EXIT_REGRESSION
  if not groups["already_broken"] and report["head"].get("exit_code") not in (0, 5):
    return EXIT_ERROR  # the head run failed without a test failing
  return EXIT_CLEAR


def exit_on_signals() -> None:
  """Turn SIGTERM/SIGHUP into SystemExit so every cleanup still runs."""
  for sig in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(sig, lambda signum, _frame: sys.exit(128 + signum))


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(
    description=__doc__.splitlines()[0],
    usage="%(prog)s --base REV [--json FILE] -- <wt-pytest arguments>")
  parser.add_argument("--base", required=True, help="revision to compare against")
  parser.add_argument("--json", help="also write the structured report here")
  parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
  args = parser.parse_args(argv)
  pytest_args = args.pytest_args[1:] if args.pytest_args[:1] == ["--"] else args.pytest_args
  exit_on_signals()
  try:
    repo = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel"))
    report = compare(repo, args.base, pytest_args)
  except Refused as exc:
    print(f"wt-pytest-compare: not now: {exc}", file=sys.stderr)
    return EXIT_REFUSED
  except (RuntimeError, OSError, ValueError) as exc:
    print(f"wt-pytest-compare: {exc}", file=sys.stderr)
    return EXIT_ERROR
  if args.json:
    Path(args.json).write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
  print(render(report))
  return exit_status(report)


if __name__ == "__main__":
  sys.exit(main())
