from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "frontend-deps.sh"
WT_NPM_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "wt-npm.sh"
REAL_FRONTEND = Path(__file__).resolve().parents[2] / "frontend"


def test_wt_npm_is_executable():
  assert os.access(WT_NPM_SCRIPT, os.X_OK)


def _status(frontend: Path) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    [
      "bash",
      "-c",
      'source "$1"; mobius_frontend_deps_status "$2"',
      "bash",
      str(SCRIPT),
      str(frontend),
    ],
    env=os.environ,
    text=True,
    capture_output=True,
    check=False,
  )


def _write_project(
  frontend: Path,
  *,
  locked_version: str = "1.1.0",
  installed_version: str | None = "1.1.0",
) -> None:
  frontend.mkdir(parents=True, exist_ok=True)
  (frontend / "package.json").write_text(json.dumps({
    "name": "dependency-proof",
    "version": "1.0.0",
    "dependencies": {"fixture-package": "^1.0.0"},
  }))
  (frontend / "package-lock.json").write_text(json.dumps({
    "name": "dependency-proof",
    "version": "1.0.0",
    "lockfileVersion": 3,
    "requires": True,
    "packages": {
      "": {
        "name": "dependency-proof",
        "version": "1.0.0",
        "dependencies": {"fixture-package": "^1.0.0"},
      },
      "node_modules/fixture-package": {"version": locked_version},
    },
  }))
  modules = frontend / "node_modules"
  modules.mkdir()
  if installed_version is not None:
    package = modules / "fixture-package"
    package.mkdir()
    (package / "package.json").write_text(json.dumps({
      "name": "fixture-package",
      "version": installed_version,
    }))


def test_frontend_dependency_status_accepts_exact_lock_symlink(tmp_path: Path):
  source = tmp_path / "source"
  review = tmp_path / "review"
  _write_project(source)
  _write_project(review, installed_version=None)
  (review / "node_modules").rmdir()
  (review / "node_modules").symlink_to(source / "node_modules")

  result = _status(review)

  assert result.returncode == 0
  assert result.stdout.strip() == "ready"


def test_frontend_dependency_status_runs_npm_at_canonical_install_root(
  tmp_path: Path,
):
  source = tmp_path / "source"
  review = tmp_path / "review"
  _write_project(source)
  _write_project(review, installed_version=None)
  (review / "node_modules").rmdir()
  (review / "node_modules").symlink_to(source / "node_modules")
  fake_bin = tmp_path / "bin"
  fake_bin.mkdir()
  observed = tmp_path / "npm-cwd"
  fake_npm = fake_bin / "npm"
  fake_npm.write_text(
    "#!/bin/sh\n"
    "pwd > \"$FRONTEND_DEPS_NPM_CWD\"\n"
    "exit 0\n"
  )
  fake_npm.chmod(0o755)

  result = subprocess.run(
    [
      "bash",
      "-c",
      'source "$1"; mobius_frontend_deps_status "$2"',
      "bash",
      str(SCRIPT),
      str(review),
    ],
    env={
      **os.environ,
      "PATH": f"{fake_bin}:{os.environ['PATH']}",
      "FRONTEND_DEPS_NPM_CWD": str(observed),
    },
    text=True,
    capture_output=True,
    check=False,
  )

  assert result.returncode == 0
  assert result.stdout.strip() == "ready"
  assert observed.read_text().strip() == str(source.resolve())


def test_frontend_dependency_status_rejects_different_lock_symlink(tmp_path: Path):
  source = tmp_path / "source"
  review = tmp_path / "review"
  _write_project(source, locked_version="1.2.6", installed_version="1.2.6")
  _write_project(review, locked_version="1.2.4", installed_version=None)
  (review / "node_modules").rmdir()
  (review / "node_modules").symlink_to(source / "node_modules")

  result = _status(review)

  assert result.returncode == 3
  assert result.stdout.strip() == "lock-mismatch"


def test_frontend_dependency_status_rejects_review_manifest_drift(
  tmp_path: Path,
):
  source = tmp_path / "source"
  review = tmp_path / "review"
  _write_project(source)
  _write_project(review, installed_version=None)
  (review / "package.json").write_text(json.dumps({
    "name": "dependency-proof",
    "version": "1.0.0",
    "dependencies": {
      "fixture-package": "^1.0.0",
      "unlocked-package": "^2.0.0",
    },
  }))
  (review / "node_modules").rmdir()
  (review / "node_modules").symlink_to(source / "node_modules")

  result = _status(review)

  assert result.returncode == 3
  assert result.stdout.strip() == "lock-mismatch"


@pytest.mark.parametrize(
  ("field", "source_value", "review_value"),
  [
    ("overrides", {"fixture-package": "1.1.0"}, {"fixture-package": "1.2.0"}),
    ("workspaces", ["packages/*"], ["packages/*", "tools/*"]),
  ],
)
def test_frontend_dependency_status_rejects_unlocked_install_field_drift(
  tmp_path: Path,
  field: str,
  source_value: object,
  review_value: object,
):
  source = tmp_path / "source"
  review = tmp_path / "review"
  _write_project(source)
  _write_project(review, installed_version=None)
  for frontend, value in ((source, source_value), (review, review_value)):
    manifest = json.loads((frontend / "package.json").read_text())
    manifest[field] = value
    (frontend / "package.json").write_text(json.dumps(manifest))
  (review / "node_modules").rmdir()
  (review / "node_modules").symlink_to(source / "node_modules")

  result = _status(review)

  assert result.returncode == 3
  assert result.stdout.strip() == "lock-mismatch"


def test_frontend_dependency_status_reports_missing_tree(tmp_path: Path):
  frontend = tmp_path / "frontend"
  frontend.mkdir()

  result = _status(frontend)

  assert result.returncode == 2
  assert result.stdout.strip() == "missing"


def test_frontend_dependency_status_reports_incomplete_tree(tmp_path: Path):
  frontend = tmp_path / "frontend"
  _write_project(frontend, installed_version=None)

  result = _status(frontend)

  assert result.returncode == 4
  assert result.stdout.strip() == "incomplete"


def test_frontend_dependency_status_rejects_semver_valid_installed_drift(
  tmp_path: Path,
):
  frontend = tmp_path / "frontend"
  _write_project(
    frontend,
    locked_version="1.1.0",
    installed_version="1.2.0",
  )

  result = _status(frontend)

  assert result.returncode == 3
  assert result.stdout.strip() == "lock-mismatch"


def _git(repo: Path, *args: str) -> None:
  subprocess.run(
    ["git", "-C", str(repo), *args],
    check=True,
    text=True,
    capture_output=True,
  )


def _worktree_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
  primary = tmp_path / "primary"
  review = tmp_path / "review"
  primary.mkdir()
  _git(primary, "init", "-b", "main")
  _git(primary, "config", "user.name", "Test")
  _git(primary, "config", "user.email", "test@example.com")
  _write_project(primary / "frontend")
  _git(primary, "add", "frontend/package.json", "frontend/package-lock.json")
  _git(primary, "commit", "-m", "fixture")
  _git(primary, "worktree", "add", "-b", "review", str(review), "main")

  fake_bin = tmp_path / "bin"
  fake_bin.mkdir()
  fake_node = fake_bin / "node"
  fake_node.write_text("#!/bin/sh\nprintf 'ready\\n'\nexit 0\n")
  fake_node.chmod(0o755)
  return primary, review, fake_bin


def test_wt_npm_does_not_truncate_lock_symlink_target(tmp_path: Path):
  _, review, fake_bin = _worktree_fixture(tmp_path)
  lock_target = tmp_path / "must-not-be-truncated"
  lock_target.write_text("durable data\n")
  lock_path = subprocess.run(
    [
      "git",
      "-C",
      str(review),
      "rev-parse",
      "--path-format=absolute",
      "--git-path",
      "mobius-wt-npm.lock",
    ],
    check=True,
    text=True,
    capture_output=True,
  ).stdout.strip()
  Path(lock_path).symlink_to(lock_target)
  fake_npm = fake_bin / "npm"
  fake_npm.write_text("#!/bin/sh\nexit 0\n")
  fake_npm.chmod(0o755)

  result = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review,
    env={
      **os.environ,
      "PATH": f"{fake_bin}:{os.environ['PATH']}",
    },
    text=True,
    capture_output=True,
    check=False,
  )

  assert result.returncode == 0, result.stderr
  assert lock_target.read_text() == "durable data\n"


@pytest.mark.parametrize("npm_exit", [0, 7])
def test_wt_npm_borrows_exact_primary_dependencies_and_releases_them(
  tmp_path: Path,
  npm_exit: int,
):
  primary, review, fake_bin = _worktree_fixture(tmp_path)
  fake_npm = fake_bin / "npm"
  fake_npm.write_text(
    "#!/bin/sh\n"
    "test -L node_modules || exit 91\n"
    "readlink -f node_modules > \"$WT_NPM_OBSERVED\"\n"
    "exit \"${WT_NPM_EXIT:-0}\"\n"
  )
  fake_npm.chmod(0o755)
  observed = tmp_path / "observed"
  env = {
    **os.environ,
    "PATH": f"{fake_bin}:{os.environ['PATH']}",
    "WT_NPM_OBSERVED": str(observed),
    "WT_NPM_EXIT": str(npm_exit),
  }

  result = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review,
    env=env,
    text=True,
    capture_output=True,
    check=False,
  )

  assert result.returncode == npm_exit, result.stderr
  assert "borrowing exact-lock dependencies" in result.stderr
  assert observed.read_text().strip() == str(
    (primary / "frontend" / "node_modules").resolve()
  )
  assert not (review / "frontend" / "node_modules").exists()
  assert not list((review / "frontend").glob(".node_modules.borrow.*"))


def test_wt_npm_does_not_unlink_replacement_symlink(tmp_path: Path):
  primary, review, fake_bin = _worktree_fixture(tmp_path)
  fake_npm = fake_bin / "npm"
  fake_npm.write_text(
    "#!/bin/sh\n"
    "unlink node_modules\n"
    "ln -s \"$WT_NPM_SHARED_MODULES\" node_modules\n"
    "exit 7\n"
  )
  fake_npm.chmod(0o755)
  shared_modules = (primary / "frontend" / "node_modules").resolve()

  result = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review,
    env={
      **os.environ,
      "PATH": f"{fake_bin}:{os.environ['PATH']}",
      "WT_NPM_SHARED_MODULES": str(shared_modules),
    },
    text=True,
    capture_output=True,
    check=False,
  )

  replacement = review / "frontend" / "node_modules"
  assert result.returncode == 7, result.stderr
  assert replacement.is_symlink()
  assert replacement.resolve() == shared_modules


def test_wt_npm_serializes_borrowers_in_one_worktree(tmp_path: Path):
  _, review, fake_bin = _worktree_fixture(tmp_path)
  fake_npm = fake_bin / "npm"
  fake_npm.write_text(
    "#!/bin/sh\n"
    "test -L node_modules || exit 91\n"
    "if [ \"$1\" = hold ]; then\n"
    "  : > \"$WT_NPM_STARTED\"\n"
    "  while [ ! -e \"$WT_NPM_RELEASE\" ]; do sleep 0.05; done\n"
    "else\n"
    "  : > \"$WT_NPM_PROBED\"\n"
    "fi\n"
    "test -L node_modules || exit 92\n"
    "exit 0\n"
  )
  fake_npm.chmod(0o755)
  started = tmp_path / "started"
  release = tmp_path / "release"
  probed = tmp_path / "probed"
  env = {
    **os.environ,
    "PATH": f"{fake_bin}:{os.environ['PATH']}",
    "WT_NPM_STARTED": str(started),
    "WT_NPM_RELEASE": str(release),
    "WT_NPM_PROBED": str(probed),
  }

  first = subprocess.Popen(
    ["bash", str(WT_NPM_SCRIPT), "hold"],
    cwd=review,
    env=env,
    text=True,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
  )
  deadline = time.monotonic() + 5
  while not started.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
  assert started.exists()
  second = subprocess.Popen(
    ["bash", str(WT_NPM_SCRIPT), "probe"],
    cwd=review,
    env=env,
    text=True,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
  )
  time.sleep(0.2)
  assert not probed.exists()
  release.touch()
  _, first_stderr = first.communicate(timeout=5)
  _, second_stderr = second.communicate(timeout=5)

  assert first.returncode == 0, first_stderr
  assert second.returncode == 0, second_stderr
  assert probed.exists()
  assert not (review / "frontend" / "node_modules").exists()


def test_wt_npm_detached_child_does_not_retain_lock(tmp_path: Path):
  _, review, fake_bin = _worktree_fixture(tmp_path)
  fake_npm = fake_bin / "npm"
  fake_npm.write_text(
    "#!/bin/sh\n"
    "if [ \"$1\" = spawn ]; then\n"
    "  (sleep 3) </dev/null >/dev/null 2>&1 &\n"
    "fi\n"
    "exit 0\n"
  )
  fake_npm.chmod(0o755)
  env = {
    **os.environ,
    "PATH": f"{fake_bin}:{os.environ['PATH']}",
  }

  first = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "spawn"],
    cwd=review,
    env=env,
    text=True,
    capture_output=True,
    check=False,
  )
  second = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "probe"],
    cwd=review,
    env=env,
    text=True,
    capture_output=True,
    check=False,
    timeout=1,
  )

  assert first.returncode == 0, first.stderr
  assert second.returncode == 0, second.stderr
  assert not (review / "frontend" / "node_modules").exists()


def test_wt_npm_releases_borrowed_tree_after_signal(tmp_path: Path):
  _, review, fake_bin = _worktree_fixture(tmp_path)
  fake_npm = fake_bin / "npm"
  fake_npm.write_text(
    "#!/bin/sh\n"
    ": > \"$WT_NPM_STARTED\"\n"
    "while :; do sleep 0.05; done\n"
  )
  fake_npm.chmod(0o755)
  started = tmp_path / "started"
  env = {
    **os.environ,
    "PATH": f"{fake_bin}:{os.environ['PATH']}",
    "WT_NPM_STARTED": str(started),
  }
  process = subprocess.Popen(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review,
    env=env,
    text=True,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    start_new_session=True,
  )
  deadline = time.monotonic() + 5
  while not started.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
  assert started.exists()

  os.killpg(process.pid, signal.SIGTERM)
  _, stderr = process.communicate(timeout=5)

  assert process.returncode == 143, stderr
  assert not (review / "frontend" / "node_modules").exists()


def test_wt_npm_pid_signal_waits_for_command_group_before_release(
  tmp_path: Path,
):
  _, review, fake_bin = _worktree_fixture(tmp_path)
  fake_npm = fake_bin / "npm"
  fake_npm.write_text(
    "#!/bin/sh\n"
    "trap ': > \"$WT_NPM_STOPPING\"; sleep 0.3; exit 143' TERM\n"
    "printf '%s\\n' \"$$\" > \"$WT_NPM_CHILD_PID\"\n"
    ": > \"$WT_NPM_STARTED\"\n"
    "while :; do sleep 0.05; done\n"
  )
  fake_npm.chmod(0o755)
  started = tmp_path / "started"
  stopping = tmp_path / "stopping"
  child_pid_path = tmp_path / "child-pid"
  env = {
    **os.environ,
    "PATH": f"{fake_bin}:{os.environ['PATH']}",
    "WT_NPM_STARTED": str(started),
    "WT_NPM_STOPPING": str(stopping),
    "WT_NPM_CHILD_PID": str(child_pid_path),
  }
  process = subprocess.Popen(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review,
    env=env,
    text=True,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    start_new_session=True,
  )
  deadline = time.monotonic() + 5
  while not started.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
  assert started.exists()

  os.kill(process.pid, signal.SIGTERM)
  deadline = time.monotonic() + 5
  while not stopping.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
  assert stopping.exists()
  assert process.poll() is None
  assert (review / "frontend" / "node_modules").is_symlink()
  _, stderr = process.communicate(timeout=5)

  assert process.returncode == 143, stderr
  assert not (review / "frontend" / "node_modules").exists()
  child_pid = int(child_pid_path.read_text())
  with pytest.raises(ProcessLookupError):
    os.kill(child_pid, 0)


def test_wt_npm_rejects_dependency_proof_drift(tmp_path: Path):
  primary, review, fake_bin = _worktree_fixture(tmp_path)
  fake_npm = fake_bin / "npm"
  fake_npm.write_text(
    "#!/bin/sh\n"
    "printf '\\n' >> \"$WT_NPM_PRIMARY_LOCK\"\n"
    "exit 0\n"
  )
  fake_npm.chmod(0o755)
  env = {
    **os.environ,
    "PATH": f"{fake_bin}:{os.environ['PATH']}",
    "WT_NPM_PRIMARY_LOCK": str(primary / "frontend" / "package-lock.json"),
  }

  result = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review,
    env=env,
    text=True,
    capture_output=True,
    check=False,
  )

  assert result.returncode == 5, result.stderr
  assert "dependency proof changed" in result.stderr
  assert not (review / "frontend" / "node_modules").exists()


@pytest.mark.parametrize('matching_sibling', [True, False])
def test_wt_npm_reuses_only_exact_lock_registered_sibling(tmp_path, matching_sibling):
  primary, review, fake_bin = _worktree_fixture(tmp_path)
  sibling = tmp_path / 'sibling with spaces'
  _git(primary, 'worktree', 'add', '-b', 'sibling', str(sibling), 'main')
  _write_project(sibling / 'frontend', locked_version='1.2.0', installed_version='1.2.0')
  _write_project(review / 'frontend', locked_version='1.2.0' if matching_sibling else '1.3.0', installed_version=None)
  (review / 'frontend/node_modules').rmdir()
  observed = tmp_path / 'borrowed'
  fake_npm = fake_bin / 'npm'
  fake_npm.write_text('#!/bin/sh\nreadlink -f node_modules > "$WT_NPM_OBSERVED"\n')
  fake_npm.chmod(0o755)
  result = subprocess.run(
    ['bash', str(WT_NPM_SCRIPT), 'test'], cwd=review,
    env={**os.environ, 'PATH': f'{fake_bin}:{os.environ["PATH"]}', 'WT_NPM_OBSERVED': str(observed)},
    text=True, capture_output=True,
  )
  if matching_sibling:
    assert result.returncode == 0, result.stderr
    assert observed.read_text().strip() == str(sibling / 'frontend/node_modules')
  else:
    assert result.returncode == 2, result.stderr
    assert not observed.exists()
  assert not (review / 'frontend/node_modules').exists()
  assert (sibling / 'frontend/node_modules').is_dir()


def test_wt_npm_keeps_tool_caches_in_command_scratch(tmp_path: Path):
  _, review, fake_bin = _worktree_fixture(tmp_path)
  fake_npm = fake_bin / "npm"
  fake_npm.write_text(
    "#!/bin/sh\n"
    "printf '%s\\n' \"$TMPDIR\" \"$MOBIUS_VITE_CACHE\" \"$NODE_COMPILE_CACHE\""
    " > \"$WT_NPM_OBSERVED\"\n"
    "mkdir -p \"$MOBIUS_VITE_CACHE\"\n"
  )
  fake_npm.chmod(0o755)
  observed = tmp_path / "observed"

  result = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review,
    env={
      **os.environ,
      "PATH": f"{fake_bin}:{os.environ['PATH']}",
      "MOBIUS_VITE_CACHE": str(tmp_path / "shared-cache"),
      "WT_NPM_OBSERVED": str(observed),
    },
    text=True,
    capture_output=True,
    check=False,
  )

  assert result.returncode == 0, result.stderr
  scratch, vite_cache, compile_cache = observed.read_text().splitlines()
  assert scratch.startswith("/tmp/mobius-wt-npm.")
  assert vite_cache == f"{scratch}/vite-cache"
  assert compile_cache == f"{scratch}/node-compile-cache"
  assert not Path(scratch).exists()
  assert not (tmp_path / "shared-cache").exists()


def _browser_test_fixture(
  tmp_path: Path, *, primary_has_package: bool = True, same_root_lock: bool = True,
) -> tuple[Path, Path, dict]:
  """A review worktree whose mounted browser tests resolve @playwright/test
  from the repository root, as Node does from frontend/. The fake node answers
  wt-npm's browser probe from ``../node_modules`` and everything else ready."""
  primary, review, fake_bin = _worktree_fixture(tmp_path)
  (fake_bin / "node").write_text(
    "#!/bin/sh\n"
    "if [ \"$1\" = --input-type=module ]; then\n"
    "  if [ -f ../node_modules/@playwright/test/package.json ]; then echo ready;"
    " else echo no-package; fi\n"
    "  exit 0\n"
    "fi\n"
    # The install check (check-frontend-deps.mjs DIR) fails for a marked tree.
    "if [ -e \"$2/node_modules/.not-from-lock\" ]; then printf 'lock-mismatch\\n'; exit 3; fi\n"
    "printf 'ready\\n'\n"
  )
  (primary / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
  (review / "package-lock.json").write_text(
    '{"lockfileVersion": 3}\n' if same_root_lock else '{"lockfileVersion": 3, "x": 1}\n'
  )
  if primary_has_package:
    package = primary / "node_modules" / "@playwright" / "test"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"name": "@playwright/test"}\n')
  (fake_bin / "npm").write_text(
    "#!/bin/sh\nreadlink -f ../node_modules > \"$WT_NPM_OBSERVED\"\n"
  )
  (fake_bin / "npm").chmod(0o755)
  env = {
    **os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}",
    "WT_NPM_OBSERVED": str(tmp_path / "observed"), "CHROME_BIN": "",
  }
  return primary, review, env


def test_wt_npm_lends_the_root_browser_test_package_to_a_checkout_outside_the_main_one(
  tmp_path: Path,
):
  # A worktree outside the main checkout (the update's merge copy among them)
  # cannot reach the root node_modules, so its mounted tests used to skip.
  primary, review, env = _browser_test_fixture(tmp_path)

  result = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "run", "-s", "test:lib:file", "--", "x.test.js"],
    cwd=review, env=env, text=True, capture_output=True, check=False,
  )

  assert result.returncode == 0, result.stderr
  assert "borrowing the browser-test package" in result.stderr
  assert (tmp_path / "observed").read_text().strip() == str(primary / "node_modules")
  assert not os.path.lexists(review / "node_modules")
  assert not list(review.glob(".node_modules.borrow.*"))
  assert (primary / "node_modules" / "@playwright" / "test").is_dir()


def test_wt_npm_refuses_a_test_run_that_would_skip_browser_tests_another_checkout_can_run(
  tmp_path: Path,
):
  _, review, env = _browser_test_fixture(tmp_path, same_root_lock=False)

  refused = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review, env=env, text=True, capture_output=True, check=False,
  )

  assert refused.returncode == 6, refused.stderr
  assert "mounted browser tests would be skipped" in refused.stderr
  assert not (tmp_path / "observed").exists()
  assert not os.path.lexists(review / "node_modules")

  # Only test runs need the browser; other commands are unaffected.
  build = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "run", "build"],
    cwd=review, env=env, text=True, capture_output=True, check=False,
  )
  assert build.returncode == 0, build.stderr


def test_wt_npm_never_replaces_a_root_node_modules_the_checkout_already_has(tmp_path: Path):
  # Its own root install, even one without the package, is never swapped for
  # a borrowed one: the run stops and names the folder in the way.
  _, review, env = _browser_test_fixture(tmp_path)
  (review / "node_modules").mkdir()
  (review / "node_modules" / "mine.txt").write_text("keep me\n")

  refused = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review, env=env, text=True, capture_output=True, check=False,
  )

  assert refused.returncode == 6, refused.stderr
  assert "node_modules is in the way" in refused.stderr
  assert "borrowing the browser-test package" not in refused.stderr
  assert (review / "node_modules" / "mine.txt").read_text() == "keep me\n"
  assert not (tmp_path / "observed").exists()


def test_wt_npm_warns_when_no_checkout_has_the_browser_test_package(tmp_path: Path):
  # The image does not ship it; refusing there would block every test run.
  _, review, env = _browser_test_fixture(tmp_path, primary_has_package=False)

  result = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review, env=env, text=True, capture_output=True, check=False,
  )

  assert result.returncode == 0, result.stderr
  assert "browser tests will be SKIPPED" in result.stderr


def test_wt_npm_refuses_a_test_run_when_the_package_resolves_but_chromium_is_missing(tmp_path: Path):
  # The package alone cannot mount a page: without an executable Chromium the
  # mounted tests would skip, so this refuses whatever other checkouts hold.
  _, review, env = _browser_test_fixture(tmp_path)
  fake_node = Path(env["PATH"].split(":")[0]) / "node"
  fake_node.write_text(
    "#!/bin/sh\n"
    "if [ \"$1\" = --input-type=module ]; then echo 'no-browser /nowhere/chromium'; exit 0; fi\n"
    "printf 'ready\\n'\n"
  )

  refused = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review, env=env, text=True, capture_output=True, check=False,
  )

  assert refused.returncode == 6, refused.stderr
  assert "no Chromium at /nowhere/chromium" in refused.stderr
  assert not (tmp_path / "observed").exists()


@pytest.mark.parametrize("case", ["could borrow", "lock differs", "no chromium"])
def test_wt_npm_runs_a_caller_that_reports_skips_without_borrowing_or_refusing(tmp_path: Path, case: str):
  # The updater's local change comparison counts skipped tests itself: it is
  # never refused, and borrows no install that would start Chromium in it.
  _, review, env = _browser_test_fixture(tmp_path, same_root_lock=case != "lock differs")
  if case == "no chromium":
    (Path(env["PATH"].split(":")[0]) / "node").write_text(
      "#!/bin/sh\n"
      "if [ \"$1\" = --input-type=module ]; then echo 'no-browser /nowhere/chromium'; exit 0; fi\n"
      "printf 'ready\\n'\n"
    )

  result = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "exec", "--no", "--", "node", "--test", "x.test.js"],
    cwd=review, env={**env, "MOBIUS_TEST_SKIPS_REPORTED": "1"}, text=True, capture_output=True, check=False,
  )

  assert result.returncode == 0, result.stderr
  assert "this caller reports skipped tests itself" in result.stderr
  assert "borrowing the browser-test package" not in result.stderr
  assert not os.path.lexists(review / "node_modules")


def test_wt_npm_lends_the_root_install_only_when_it_is_built_from_its_lock(tmp_path: Path):
  # The same proof as a frontend loan: an identical lock is not enough when
  # the donor's install does not match it.
  primary, review, env = _browser_test_fixture(tmp_path)
  (primary / "node_modules" / ".not-from-lock").write_text("")

  refused = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review, env=env, text=True, capture_output=True, check=False,
  )

  assert refused.returncode == 6, refused.stderr
  assert f"it is installed in {primary}" in refused.stderr
  assert "borrowing the browser-test package" not in refused.stderr
  assert not (tmp_path / "observed").exists()
  assert not os.path.lexists(review / "node_modules")


def test_wt_npm_rejects_root_dependency_proof_drift(tmp_path: Path):
  primary, review, env = _browser_test_fixture(tmp_path)
  (Path(env["PATH"].split(":")[0]) / "npm").write_text(
    "#!/bin/sh\nprintf '\\n' >> \"$WT_NPM_PRIMARY_ROOT_LOCK\"\n"
  )

  result = subprocess.run(
    ["bash", str(WT_NPM_SCRIPT), "test"],
    cwd=review, env={**env, "WT_NPM_PRIMARY_ROOT_LOCK": str(primary / "package-lock.json")},
    text=True, capture_output=True, check=False,
  )

  assert result.returncode == 5, result.stderr
  assert "borrowing the browser-test package" in result.stderr
  assert "dependency proof changed" in result.stderr
  assert not os.path.lexists(review / "node_modules")


def _wt_npm_bash_function(name: str) -> str:
  text = WT_NPM_SCRIPT.read_text()
  start = text.index(f"\n{name}() {{\n") + 1
  return text[start:text.index("\n}\n", start) + 3]


_NPM_COMMANDS = [
  [], ["install"], ["test"], ["t"], ["tst"], ["test", "--", "x.test.js"],
  ["run", "test"], ["run", "-s", "test:lib:file", "--", "x.test.js"], ["run", "-s", "--", "test"],
  ["run-script", "test:hooks"], ["rum", "test:x"], ["urn", "build"], ["run", "build"],
  ["run", "testing"], ["run", "lint", "test"], ["run", "-s"], ["run"],
  ["exec", "--", "node", "--test", "x.test.js"], ["x", "node", "--test"],
  ["exec", "--no", "--", "node", "--test", "a.test.js"], ["exec", "--no", "node", "--test"],
  ["exec", "--", "vite"], ["exec", "--", "node", "script.mjs"], ["exec", "node", "--", "--test"],
]


def test_wt_npm_and_heavy_run_admission_agree_on_what_runs_tests():
  # wt-npm.sh has its own copy of heavy_test_admission.npm_runs_tests; this
  # keeps the two in step.
  script = Path(__file__).resolve().parents[1] / "scripts" / "heavy_test_admission.py"
  spec = importlib.util.spec_from_file_location("heavy_test_admission_for_wt_npm", script)
  admission = importlib.util.module_from_spec(spec)
  sys.modules[spec.name] = admission
  spec.loader.exec_module(admission)
  function = _wt_npm_bash_function("npm_runs_tests")
  for command in _NPM_COMMANDS:
    in_bash = subprocess.run(
      ["bash", "-c", function + 'npm_runs_tests "$@"', "bash", *command],
      text=True, capture_output=True, check=False,
    ).returncode == 0
    assert in_bash == admission.npm_runs_tests(command), command


def _mounts_pages(*npm_args: str, frontend: Path = REAL_FRONTEND) -> str:
  """wt-npm's answer to whether a run loads a mounted browser test, asked of
  the real frontend's package.json and test files."""
  source = re.search(
    r"^read -r -d '' RUN_MOUNTS_PAGES_JS <<'JS'\n(.*?)^JS$", WT_NPM_SCRIPT.read_text(), re.S | re.M,
  ).group(1)
  return subprocess.run(
    ["node", "--input-type=module", "-e", source, *npm_args],
    cwd=frontend, text=True, capture_output=True, check=True,
  ).stdout.strip()


_BROWSER_TEST = "src/lib/__tests__/customizationPreview.test.js"  # imports @playwright/test
_HARNESS_TEST = "src/components/ChatView/__tests__/ownerBlockSelect.test.js"  # through a harness
_PLAIN_TEST = "src/lib/__tests__/accountLinkBroker.test.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
@pytest.mark.parametrize(("npm_args", "expected"), [
  (["test"], "yes"),
  (["run", "-s", "test:lib"], "yes"),
  (["run", "-s", "test:hooks"], "yes"),
  (["run", "test:coverage"], "yes"),
  (["run", "-s", "test:lib:shard", "--", "--shard=1/4"], "yes"),
  (["run", "-s", "test:lib:file", "--", _BROWSER_TEST], "yes"),
  (["run", "-s", "test:lib:file", "--", _PLAIN_TEST, _HARNESS_TEST], "yes"),
  (["exec", "--no", "--", "node", "--test", _BROWSER_TEST], "yes"),
  (["run", "-s", "test:lib:file", "--", "src/lib/__tests__/*Preview.test.js"], "yes"),
  (["exec", "--no", "--", "node", "--test", "src/lib/__tests__/account*.test.js"], "yes"),
  (["run", "-s", "test:lib:file", "--", "src/lib/__tests__/+(accountLinkBroker|customizationPreview).test.js"], "yes"),
  (["exec", "--no", "--", "node", "--test", "src/lib/__tests__/@(accountLinkBroker).test.js"], "yes"),
  # No file named: Node runs its default set; the pattern's value is no file.
  (["exec", "--no", "--", "node", "--test", "--test-name-pattern", "broker"], "yes"),
  (["run", "-s", "test:structure"], "no"),
  (["run", "test:overlays"], "no"),
  (["run", "-s", "test:frame-tokens"], "no"),
  (["run", "-s", "test:lib:file", "--", _PLAIN_TEST], "no"),
  (["exec", "--no", "--", "node", "--test", _PLAIN_TEST], "no"),
  (["exec", "--no", "--", "node", "--test", "--test-name-pattern", "broker", _PLAIN_TEST], "no"),
])
def test_wt_npm_reads_which_runs_load_mounted_browser_tests_from_package_json(npm_args, expected):
  for path in (_BROWSER_TEST, _HARNESS_TEST, _PLAIN_TEST):
    assert (REAL_FRONTEND / path).is_file(), path
  assert "@playwright/test" in (REAL_FRONTEND / _BROWSER_TEST).read_text()
  assert "@playwright/test" not in (REAL_FRONTEND / _HARNESS_TEST).read_text()
  assert _mounts_pages(*npm_args) == expected


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_wt_npm_refuses_only_runs_that_would_load_mounted_browser_tests(tmp_path: Path):
  # With another checkout holding the package on a different root lock, only
  # a run that would load a mounted browser test is refused: check scripts
  # and unit tests that open no page still run.
  _, review, env = _browser_test_fixture(tmp_path, same_root_lock=False)
  frontend = review / "frontend"
  manifest = json.loads((frontend / "package.json").read_text())
  manifest["scripts"] = json.loads((REAL_FRONTEND / "package.json").read_text())["scripts"]
  (frontend / "package.json").write_text(json.dumps(manifest))
  (frontend / "scripts").mkdir()
  for name in ("check-structural-test-allowlist.mjs", "check-pane-overlays.mjs"):
    shutil.copy(REAL_FRONTEND / "scripts" / name, frontend / "scripts" / name)
  (frontend / "src" / "lib").mkdir(parents=True)
  (frontend / "src" / "lib" / "pure.test.js").write_text("import { test } from 'node:test'\n")
  (frontend / "src" / "lib" / "mounted.test.js").write_text("import { chromium } from '@playwright/test'\n")
  fake_node = Path(env["PATH"].split(":")[0]) / "node"
  fake_node.write_text(
    "#!/bin/sh\n"
    f"case \"$3\" in *scriptRuns*) exec {shutil.which('node')} \"$@\" ;; esac\n"
    + fake_node.read_text().removeprefix("#!/bin/sh\n")
  )

  def run(*npm_args):
    return subprocess.run(
      ["bash", str(WT_NPM_SCRIPT), *npm_args], cwd=review, env=env, text=True, capture_output=True, check=False,
    )

  for npm_args in (
    ["run", "-s", "test:lib:file", "--", "src/lib/pure.test.js"], ["run", "test:structure"], ["run", "test:overlays"],
  ):
    allowed = run(*npm_args)
    assert allowed.returncode == 0, (npm_args, allowed.stderr)
    assert "browser tests" not in allowed.stderr
  for npm_args in (["run", "-s", "test:lib:file", "--", "src/lib/mounted.test.js"], ["run", "-s", "test:lib"]):
    refused = run(*npm_args)
    assert refused.returncode == 6, (npm_args, refused.stderr)
    assert "mounted browser tests would be skipped" in refused.stderr
