"""Local test runners size heavy runs to free memory and run them one at a time."""

import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "backend" / "scripts" / "heavy_test_admission.py"
_spec = importlib.util.spec_from_file_location("heavy_test_admission", SCRIPT)
admission = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = admission  # dataclasses resolve their module by name
_spec.loader.exec_module(admission)

GIB = admission.GIB
PER_WORKER = admission.BACKEND_XDIST_WORKER_BYTES


def _capacity(limit_gib, used_gib, cpu=8):
  return admission.Capacity(
    cpu_workers=cpu, limit_bytes=int(limit_gib * GIB), working_set_bytes=int(used_gib * GIB),
  )


@pytest.mark.parametrize(("limit", "used", "cpu", "expected"), [
  # 4 GiB: background line 2.8 GiB, 1.5 GiB in use leaves 1.3 GiB, two workers.
  (4, 1.5, 4, 2),
  # 10 GiB: background line 8 GiB, 2 GiB in use leaves 6 GiB; CPU caps at 8.
  (10, 2, 8, 8),
  # The same 10 GiB box under load fits fewer, never a fixed number.
  (10, 6, 8, 3),
  # A larger machine runs wider: 32 GiB, background line 27.8 GiB, 16 CPUs.
  (32, 4, 16, 16),
])
def test_worker_count_is_the_smaller_of_cpu_quota_and_free_memory(limit, used, cpu, expected):
  plan = admission.plan_workers(None, _capacity(limit, used, cpu), PER_WORKER)
  assert plan.workers == expected
  assert "background line" in plan.reason


def test_an_explicit_worker_request_is_capped_by_memory_not_passed_through():
  assert admission.plan_workers(16, _capacity(4, 1.5, 4), PER_WORKER).workers == 2
  assert admission.plan_workers(3, _capacity(10, 2), PER_WORKER).workers == 3


def test_test_runs_stop_at_the_same_line_as_background_agent_turns():
  from app.resource_pressure import background_memory_line_bytes
  capacity = _capacity(10, 0)
  assert capacity.headroom_bytes == background_memory_line_bytes(10 * GIB)


def test_memory_already_in_use_past_the_reserve_fits_no_worker():
  assert admission.plan_workers(None, _capacity(4, 3.5), PER_WORKER).workers == 0


@pytest.mark.parametrize(("cpu_max", "count", "expected"), [
  ("max 100000", 8, 8),
  ("400000 100000", 8, 4),
  ("150000 100000", 8, 2),
  ("800000 100000", 2, 2),
  (None, 3, 3),
])
def test_cpu_quota_comes_from_cpu_max(cpu_max, count, expected):
  assert admission.cpu_quota_workers(cpu_max, count) == expected


@pytest.fixture
def backend(tmp_path):
  (tmp_path / "tests").mkdir()
  (tmp_path / "tests" / "test_one.py").write_text("")
  return tmp_path


@pytest.mark.parametrize("args", [
  ["tests/test_one.py", "-q"],
  ["tests/test_one.py::test_case", "-x"],
  ["tests/test_one.py", "-n", "1"],
  ["tests/test_one.py", "-n0"],
])
def test_focused_file_runs_stay_unlocked_and_untouched(backend, args):
  run = admission.classify_pytest(args, backend)
  assert not run.heavy
  assert run.args == args


@pytest.mark.parametrize(("args", "requested", "rest"), [
  ([], 0, []),
  (["-q"], 0, ["-q"]),
  (["tests"], 0, ["tests"]),
  (["-k", "name"], 0, ["-k", "name"]),
  (["-n", "auto", "-q"], None, ["-q"]),
  (["-nauto"], None, []),
  (["--numprocesses=4", "tests/test_one.py"], 4, ["tests/test_one.py"]),
  (["--numprocesses", "logical"], None, []),
  (["tests/test_one.py", "-n4"], 4, ["tests/test_one.py"]),
])
def test_full_and_multi_worker_runs_are_heavy_with_n_removed(backend, args, requested, rest):
  run = admission.classify_pytest(args, backend)
  assert run.heavy
  assert run.requested == requested
  assert run.args == rest


def test_frontend_suites_are_heavy_when_they_fan_out_over_the_concurrency_variable():
  scripts = json.loads((REPO / "frontend" / "package.json").read_text())["scripts"]
  concurrent = lambda *args: admission.npm_script_is_concurrent(  # noqa: E731
    admission.npm_script_name(list(args)), scripts,
  )
  assert concurrent("test")
  assert concurrent("run", "-s", "test:lib")
  assert concurrent("run", "test:coverage")
  assert not concurrent("run", "-s", "test:lib:file", "--", "src/lib/x.test.js")
  assert not concurrent("run", "build")
  assert not concurrent("ci")


def test_admission_waits_a_bounded_time_then_refuses_when_no_worker_fits(monkeypatch):
  monkeypatch.delenv(admission.WORKERS_OVERRIDE_ENV, raising=False)
  now = [0.0]
  readings = iter([_capacity(4, 3.5), _capacity(4, 3.5), _capacity(4, 1.5)])
  plan = admission.admit_workers(
    None, PER_WORKER, measure=lambda: next(readings), wait_seconds=30,
    clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s),
  )
  assert plan.workers == 2

  with pytest.raises(admission.Refused, match="not enough free memory"):
    admission.admit_workers(
      None, PER_WORKER, measure=lambda: _capacity(4, 3.5), wait_seconds=30,
      clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s),
    )


def test_explicit_worker_override_skips_measurement(monkeypatch):
  monkeypatch.setenv(admission.WORKERS_OVERRIDE_ENV, "12")
  plan = admission.admit_workers(
    None, PER_WORKER, measure=lambda: pytest.fail("measured"), wait_seconds=0,
  )
  assert plan.workers == 12


def test_a_second_heavy_run_is_refused_while_the_first_holds_the_lock(tmp_path):
  lock = tmp_path / "heavy.lock"
  with open(lock, "a") as first, open(lock, "a") as second:
    admission.acquire_heavy_lock(first.fileno(), wait_seconds=0)
    with pytest.raises(admission.Refused, match="hosted pull-request checks"):
      admission.acquire_heavy_lock(second.fileno(), wait_seconds=0)
    fcntl.flock(first.fileno(), fcntl.LOCK_UN)
    admission.acquire_heavy_lock(second.fileno(), wait_seconds=0)


_CONCURRENCY_PROBE = (
  "node -e \"process.stdout.write('concurrency=' + (process.env.MOBIUS_TEST_CONCURRENCY ?? 'unset'))\""
)


@pytest.fixture
def hooked_checkout(tmp_path):
  """A clone with the hooks installed as pre-push runs them: wt-npm.sh is a
  copy in the Git hooks directory, so nothing beside it is a checkout, and a
  dependency-free frontend whose test script fans out over
  MOBIUS_TEST_CONCURRENCY, which makes it a heavy suite."""
  for tool in ("git", "node", "npm", "flock", "setsid"):
    if shutil.which(tool) is None:
      pytest.skip(f"{tool} is not installed")
  repo = tmp_path / "repo"
  for path in (
    "scripts/install-hooks.sh", "scripts/pre-commit.sh", "scripts/wt-npm.sh",
    "scripts/frontend-deps.sh", "scripts/check-frontend-deps.mjs",
  ):
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO / path, repo / path)
  (repo / "scripts" / "githooks").mkdir()
  frontend = repo / "frontend"
  (frontend / "node_modules").mkdir(parents=True)
  (frontend / "package.json").write_text(json.dumps({
    "name": "probe", "version": "1.0.0", "scripts": {"test": _CONCURRENCY_PROBE},
  }))
  (frontend / "package-lock.json").write_text(json.dumps({
    "name": "probe", "version": "1.0.0", "lockfileVersion": 3,
    "packages": {"": {"name": "probe", "version": "1.0.0"}},
  }))
  subprocess.run(["git", "init", "-q", str(repo)], check=True)
  subprocess.run(["bash", "scripts/install-hooks.sh"], cwd=repo, check=True, capture_output=True)
  return repo


def _installed_wt_npm(checkout, *args, hooks=None):
  env = {k: v for k, v in os.environ.items() if k != "MOBIUS_TEST_CONCURRENCY"}
  hooks = hooks or checkout / ".git" / "hooks"
  return subprocess.run(
    ["bash", str(hooks / "wt-npm.sh"), *args],
    cwd=checkout, env=env, capture_output=True, text=True, timeout=120,
  )


def test_installed_hook_runner_says_so_when_no_checkout_has_admission(hooked_checkout):
  """Neither this checkout nor the main one has the tool; the suite still
  runs, and the skipped admission is reported rather than silent."""
  result = _installed_wt_npm(hooked_checkout, "test")
  assert result.returncode == 0, result.stderr
  assert result.stdout.strip().endswith("concurrency=unset")
  assert "heavy-run admission skipped" in result.stderr


def _stub_admission(checkout, workers):
  tool = checkout / "backend" / "scripts" / "heavy_test_admission.py"
  tool.parent.mkdir(parents=True)
  tool.write_text(
    "import sys\n"
    "assert sys.argv[1:4] == ['npm', '--lock-fd', '8'], sys.argv\n"
    "assert '--frontend-dir' in sys.argv and sys.argv[-1] == 'test', sys.argv\n"
    f"sys.stdout.write('{workers}')\n"
  )


def test_installed_hook_runner_admits_with_the_checkouts_own_tool(hooked_checkout):
  """The copy in the hooks directory finds admission in the checkout under
  test, and the concurrency it grants reaches the suite."""
  _stub_admission(hooked_checkout, 3)
  result = _installed_wt_npm(hooked_checkout, "test")
  assert result.returncode == 0, result.stderr
  assert result.stdout.strip().endswith("concurrency=3")


def test_installed_hook_runner_falls_back_to_the_main_checkouts_tool(hooked_checkout, tmp_path):
  """A linked worktree on an older branch without the tool is still admitted,
  by the main checkout's copy."""
  git = ["git", "-C", str(hooked_checkout), "-c", "user.name=t", "-c", "user.email=t@invalid"]
  subprocess.run([*git, "add", "-A"], check=True)
  subprocess.run([*git, "commit", "-qm", "base", "--no-verify"], check=True)
  older = tmp_path / "older"
  subprocess.run([*git, "worktree", "add", "-q", str(older)], check=True)
  (older / "frontend" / "node_modules").mkdir()
  _stub_admission(hooked_checkout, 2)  # untracked: only the main checkout has it
  result = _installed_wt_npm(older, "test", hooks=hooked_checkout / ".git" / "hooks")
  assert result.returncode == 0, result.stderr
  assert result.stdout.strip().endswith("concurrency=2")


def test_both_wrappers_are_refused_while_another_run_holds_the_one_heavy_lock(tmp_path):
  """wt-pytest.sh and wt-npm.sh take the same container-wide lock: while it is
  held, a multi-worker pytest run and a full frontend suite are both refused
  with exit 75 before running anything."""
  for tool in ("git", "node", "npm", "flock", "setsid"):
    if shutil.which(tool) is None:
      pytest.skip(f"{tool} is not installed")
  lock = tmp_path / "heavy.lock"
  env = {
    k: v for k, v in os.environ.items()
    if k not in ("MOBIUS_TEST_WORKERS", "MOBIUS_TEST_CONCURRENCY")
  }
  env.update(
    MOBIUS_HEAVY_TEST_LOCK=str(lock), MOBIUS_HEAVY_TEST_WAIT="0",
    MOBIUS_WT_PYTEST_NODE_DRIFT="1",
  )
  with open(lock, "a") as held:
    fcntl.flock(held.fileno(), fcntl.LOCK_EX)
    for wrapper, args in (("wt-pytest.sh", ["-n", "2", "-q"]), ("wt-npm.sh", ["test"])):
      result = subprocess.run(
        ["bash", str(REPO / "scripts" / wrapper), *args],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
      )
      assert result.returncode == admission.EXIT_REFUSED, (wrapper, result.stderr)
      assert "another heavy test run is active" in result.stderr, wrapper
