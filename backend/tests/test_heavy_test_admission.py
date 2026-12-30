"""Local test runners size heavy runs to free memory and run them one at a time."""

import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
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


@pytest.fixture(autouse=True)
def own_starting_runs(tmp_path, monkeypatch):
  """These tests must neither count this container's real test runs nor leave
  records for them."""
  monkeypatch.setenv("MOBIUS_HEAVY_TEST_LOCK", str(tmp_path / "ledger.lock"))
  monkeypatch.delenv(admission.RUN_PID_ENV, raising=False)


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
    admission.npm_script_name(list(args), scripts), scripts,
  )
  assert concurrent("test")
  assert concurrent("run", "-s", "test:lib")
  assert concurrent("run", "test:coverage")
  assert concurrent("run", "--loglevel", "error", "test:lib")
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

  with pytest.raises(admission.Refused, match="under one test worker"):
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


# --- focused runs: sized to free RAM, never locked -------------------------


@pytest.fixture
def held_heavy_lock(tmp_path):
  """A heavy run holds the container-wide lock; yields a second descriptor on
  the same lock file, as the wrapper passes to a focused run."""
  lock = tmp_path / "heavy.lock"
  with open(lock, "a") as heavy, open(lock, "a") as focused:
    admission.acquire_heavy_lock(heavy.fileno(), wait_seconds=0)
    yield focused.fileno()


@pytest.fixture
def frontend(tmp_path):
  scripts = json.loads((REPO / "frontend" / "package.json").read_text())["scripts"]
  (tmp_path / "frontend").mkdir()
  (tmp_path / "frontend" / "package.json").write_text(json.dumps({"scripts": scripts}))
  return tmp_path / "frontend"


@pytest.fixture
def no_override(monkeypatch):
  """No override, a short real wait, and a fixed background line at 70% of the
  limit, so these figures do not move with the owner's reserve policy."""
  monkeypatch.delenv(admission.WORKERS_OVERRIDE_ENV, raising=False)
  monkeypatch.setenv(admission.WAIT_ENV, "0.05")
  monkeypatch.setattr(admission, "background_memory_line_bytes", lambda limit: int(limit * 0.7))


def _focused_pytest(lock_fd, backend, measure):
  return admission.main(
    ["pytest", "--lock-fd", str(lock_fd), "--backend-dir", str(backend),
     "--", "tests/test_one.py", "-q"],
    measure=measure,
  )


def _focused_npm(lock_fd, frontend, measure):
  return admission.main(
    ["npm", "--lock-fd", str(lock_fd), "--frontend-dir", str(frontend),
     "--", "run", "-s", "test:lib:file", "--", "src/lib/x.test.js"],
    measure=measure,
  )


def _npm_exec_node_test(lock_fd, frontend, measure):
  """How the platform update's local change tests run frontend files."""
  return admission.main(
    ["npm", "--lock-fd", str(lock_fd), "--frontend-dir", str(frontend),
     "--", "exec", "--no", "--", "node", "--loader=./x.mjs", "--test",
     "--test-concurrency=1", "src/lib/x.test.js"],
    measure=measure,
  )


def test_a_focused_run_with_room_starts_at_once_while_a_heavy_run_holds_the_lock(
  no_override, held_heavy_lock, backend, frontend, capsys,
):
  readings = []
  measure = lambda: readings.append(1) or _capacity(10, 2)  # noqa: E731
  assert _focused_pytest(held_heavy_lock, backend, measure) == 0
  assert capsys.readouterr().out == "tests/test_one.py\0-q\0"
  assert _focused_npm(held_heavy_lock, frontend, measure) == 0
  assert capsys.readouterr().out == ""  # no concurrency, so no lock kept by wt-npm
  assert len(readings) == 2  # one measurement each, no polling


def test_a_focused_run_without_room_waits_then_is_refused_with_exit_75(
  no_override, held_heavy_lock, backend, frontend, capsys,
):
  # 4 GiB: background line 2.8 GiB, 2.6 GiB in use leaves less than one worker.
  for run, tree, worker_mib in (
    (_focused_pytest, backend, 650), (_focused_npm, frontend, 1000),
    (_npm_exec_node_test, frontend, 1000),
  ):
    readings = []
    full = lambda: readings.append(1) or _capacity(4, 2.6)  # noqa: E731
    assert run(held_heavy_lock, tree, full) == admission.EXIT_REFUSED
    err = capsys.readouterr().err
    assert (
      f"free RAM below the background line is under one test worker ({worker_mib} MiB)"
    ) in err
    assert "2.6 GiB" in err  # the measured figures are kept
    assert "Retry after other work finishes, or use the hosted pull-request checks" in err
    assert "focused" not in err
    assert "waiting up to" in err
    assert len(readings) >= 2  # it re-measured before giving up


def test_a_focused_run_starts_when_room_returns_within_the_wait(no_override):
  now = [0.0]
  readings = iter([_capacity(4, 2.6), _capacity(4, 2.6), _capacity(4, 1.5)])
  admission.admit_workers(
    1, PER_WORKER, measure=lambda: next(readings), wait_seconds=30,
    clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s),
  )
  assert 0 < now[0] < 30


def test_focused_runs_proceed_side_by_side_while_ram_has_room_for_each(
  no_override, held_heavy_lock, backend,
):
  """No focused run waits on another: each is admitted on the RAM left after
  those already running, and only the one that does not fit is refused."""
  running = []

  def measure():  # each admitted run is using one worker's estimate
    return admission.Capacity(
      cpu_workers=8, limit_bytes=4 * GIB,
      working_set_bytes=int(1.2 * GIB) + len(running) * PER_WORKER,
    )

  # 4 GiB: background line 2.8 GiB, 1.2 GiB idle leaves room for two runs.
  for _ in range(2):
    assert _focused_pytest(held_heavy_lock, backend, measure) == 0
    running.append("run")
  assert _focused_pytest(held_heavy_lock, backend, measure) == admission.EXIT_REFUSED


@pytest.fixture
def start_wrapper():
  """Start a process standing for one run's wrapper; all are ended afterwards."""
  started = []

  def start(*argv):
    process = subprocess.Popen(argv or ("sleep", "60"), stdout=subprocess.PIPE)
    started.append(process)
    return process

  yield start
  for process in started:
    process.kill()
    process.wait()


def _start_run(monkeypatch, wrapper, lock_fd, backend, measure):
  monkeypatch.setenv(admission.RUN_PID_ENV, str(wrapper.pid))
  return _focused_pytest(lock_fd, backend, measure)


def test_runs_that_start_together_are_not_admitted_into_the_same_free_room(
  no_override, monkeypatch, held_heavy_lock, backend, start_wrapper, capsys,
):
  # 4 GiB: background line 2.8 GiB, 1.9 GiB in use leaves room for one run.
  # The first has only just started, so the measured figure has not moved.
  measure = lambda: _capacity(4, 1.9)  # noqa: E731
  first, second = start_wrapper(), start_wrapper()
  assert _start_run(monkeypatch, first, held_heavy_lock, backend, measure) == 0
  assert _start_run(monkeypatch, second, held_heavy_lock, backend, measure) == admission.EXIT_REFUSED
  assert "0.6 GiB for runs still starting" in capsys.readouterr().err

  # However the first run ends, its room is free again.
  first.kill()
  first.wait()
  assert _start_run(monkeypatch, second, held_heavy_lock, backend, measure) == 0


def test_a_run_owes_only_what_it_has_not_used_yet(tmp_path, start_wrapper):
  starting = admission.StartingRuns(tmp_path / "runs")
  grown = start_wrapper("bash", "-c", (
    f"{sys.executable} -c 'import time; held = bytearray(b\"x\") * (200 << 20); "
    "print(\"grown\", flush=True); time.sleep(60)'; :"
  ))
  assert grown.stdout.readline() == b"grown\n"
  with starting.exclusive():
    starting.record(grown.pid, 500 * admission.MIB)  # the wrapper's child holds the memory
    assert 200 * admission.MIB < starting.owed_bytes() < 300 * admission.MIB
    starting.record(grown.pid, 100 * admission.MIB)
    assert starting.owed_bytes() == 0  # past its estimate: already measured, never negative


def test_a_record_whose_pid_now_belongs_to_another_process_is_dropped(tmp_path, start_wrapper):
  starting = admission.StartingRuns(tmp_path / "runs")
  with starting.exclusive():
    stale = tmp_path / "runs" / f"{start_wrapper().pid}-1"
    stale.write_text(str(GIB))
    assert starting.owed_bytes() == 0
    assert not stale.exists()


def test_a_run_that_has_ended_holds_no_room_before_its_parent_collects_it(tmp_path, start_wrapper):
  starting = admission.StartingRuns(tmp_path / "runs")
  run = start_wrapper()
  with starting.exclusive():
    starting.record(run.pid, GIB)
    assert starting.owed_bytes() > 0
    run.kill()
    assert run.stdout.read() == b""  # it has exited; nothing has waited for it
    deadline = time.monotonic() + 10
    while starting.owed_bytes() and time.monotonic() < deadline:
      time.sleep(0.01)
    assert starting.owed_bytes() == 0


def test_a_run_past_its_start_leaves_the_room_it_never_used_to_others(tmp_path, start_wrapper):
  starting = admission.StartingRuns(tmp_path / "runs")
  run = start_wrapper()
  with starting.exclusive():
    starting.record(run.pid, GIB)
    (record,) = (tmp_path / "runs").glob(f"{run.pid}-*")
    admitted = record.stat().st_mtime
    os.utime(record, (admitted, admitted - admission.STARTING_SECONDS + 30))
    assert starting.owed_bytes() > 0
    os.utime(record, (admitted, admitted - admission.STARTING_SECONDS - 1))
    assert starting.owed_bytes() == 0


def test_a_run_waiting_for_room_leaves_its_worktree_to_other_commands(
  no_override, monkeypatch, tmp_path,
):
  """It waits its turn before it is measured, holds the turn once admitted, and
  gives it up while there is no room."""
  lock = tmp_path / "worktree.lock"
  with open(lock, "a") as own, open(lock, "a") as other:
    monkeypatch.setenv(admission.TURN_FD_ENV, str(own.fileno()))

    def taken():
      try:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except BlockingIOError:
        return True
      fcntl.flock(other, fcntl.LOCK_UN)
      return False

    seen, rooms = [], iter([_capacity(4, 2.6), _capacity(4, 1)])
    admission.admit_workers(
      1, PER_WORKER, wait_seconds=60,
      measure=lambda: seen.append(("measured", taken())) or next(rooms),
      sleep=lambda _seconds: seen.append(("waiting", taken())),
    )
    assert seen == [("measured", True), ("waiting", False), ("measured", True)]
    assert taken()


@pytest.mark.skipif(not hasattr(admission.resource, "prlimit"), reason="Linux only")
@pytest.mark.parametrize(("command", "capped"), [
  ("run -s test:lib:file -- src/lib/x.test.js", True),
  ("run build", False),
])
def test_one_process_of_a_test_run_cannot_fill_the_container(
  no_override, monkeypatch, frontend, command, capped,
):
  """What the wrapper starts after admission inherits the ceiling. The probe
  maps the memory without touching it, so nothing is really used."""
  monkeypatch.setenv(admission.WORKERS_OVERRIDE_ENV, "1")
  result = subprocess.run(["bash", "-c", (
    # This test's own run is capped too; start from the hard limit.
    "ulimit -S -d $(ulimit -H -d); "
    f"{admission.RUN_PID_ENV}=$$ {sys.executable} {SCRIPT} npm --lock-fd 0"
    f" --frontend-dir {frontend} -- {command} && {sys.executable} -c 'import mmap;"
    f" mmap.mmap(-1, {admission.PROCESS_DATA_LIMIT_BYTES}, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)'"
  )], capture_output=True, text=True, timeout=60)
  assert (result.returncode != 0) == capped, result.stderr
  assert ("Cannot allocate memory" in result.stderr) == capped


def test_a_focused_run_starts_at_once_when_memory_cannot_be_measured(
  no_override, monkeypatch, held_heavy_lock, backend, frontend,
):
  monkeypatch.setenv(admission.WAIT_ENV, "30")
  readings = []
  unknown = lambda: readings.append(1) or admission.Capacity(cpu_workers=8)  # noqa: E731
  started = time.monotonic()
  assert _focused_pytest(held_heavy_lock, backend, unknown) == 0
  assert _npm_exec_node_test(held_heavy_lock, frontend, unknown) == 0
  assert len(readings) == 2  # one reading each: neither polled for room
  assert time.monotonic() - started < 5  # well inside one poll interval


def test_npm_exec_of_node_test_is_a_focused_test_run(no_override, held_heavy_lock, frontend):
  readings = []
  measure = lambda: readings.append(1) or _capacity(10, 2)  # noqa: E731
  assert _npm_exec_node_test(held_heavy_lock, frontend, measure) == 0
  assert len(readings) == 1
  assert admission.npm_runs_tests(["x", "node", "--test", "a.test.js"], {})
  assert not admission.npm_runs_tests(["exec", "--", "node", "scripts/build.mjs"], {})
  assert not admission.npm_runs_tests(["exec", "--", "eslint", "--test"], {})
  # Without a readable package.json, the script asked for still counts.
  assert admission.npm_runs_tests(["run", "-s", "test:lib"], {})


@pytest.mark.parametrize(("command", "answer"), [
  (["test"], "yes"), (["t"], "yes"), (["test", "--", "x.test.js"], "yes"),
  (["run", "-s", "test:lib:file", "--", "x.test.js"], "yes"), (["run-script", "test:hooks"], "yes"),
  (["exec", "--no", "--", "node", "--test", "x.test.js"], "yes"),
  (["-s", "test"], "yes"), (["--silent", "run", "test:lib"], "yes"), (["-s", "run", "build"], "no"),
  (["--loglevel", "error", "run", "-s", "test:lib:file"], "yes"), (["--loglevel", "error", "test"], "yes"),
  (["--loglevel", "error", "exec", "--", "node", "--test", "x.test.js"], "yes"),
  (["--loglevel", "error", "run", "build"], "no"), (["--loglevel", "error", "install"], "no"),
  (["run", "--loglevel", "error", "test:lib"], "yes"), (["run", "--loglevel", "error", "build"], "no"),
  (["run", "-s", "test:lib:file", "x.test.js"], "yes"), (["run", "-s", "testing"], "no"),
  (["--loglevel", "error", "install", "test"], "no"), (["--loglevel=error", "view", "t"], "no"),
  ([], "no"), (["install"], "no"), (["run", "build"], "no"), (["run", "testing"], "no"),
  (["exec", "--", "node", "script.mjs"], "no"),
])
def test_wt_npm_can_ask_whether_a_command_runs_tests(capsys, command, answer):
  assert admission.main(["npm-runs-tests", "--", *command]) == 0
  assert capsys.readouterr().out == f"{answer}\n"


def test_explicit_worker_override_starts_a_focused_run_without_measuring(
  monkeypatch, held_heavy_lock, backend,
):
  monkeypatch.setenv(admission.WORKERS_OVERRIDE_ENV, "1")
  assert _focused_pytest(
    held_heavy_lock, backend, lambda: pytest.fail("measured"),
  ) == 0


def test_non_test_npm_commands_are_not_admitted(no_override, held_heavy_lock, frontend):
  for args in (["run", "build"], ["ci"], ["run", "lint"]):
    assert admission.main(
      ["npm", "--lock-fd", str(held_heavy_lock), "--frontend-dir", str(frontend), "--", *args],
      measure=lambda: pytest.fail("measured"),
    ) == 0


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


def _until(condition):
  deadline = time.monotonic() + 60
  while not condition():
    assert time.monotonic() < deadline, "timed out"
    time.sleep(0.02)


def test_a_run_queued_behind_another_in_its_worktree_holds_no_room(hooked_checkout, tmp_path):
  """npm runs in one worktree take turns. Only the one whose turn it is counts
  as starting; the next is recorded when its own turn comes."""
  package = hooked_checkout / "frontend" / "package.json"
  package.write_text(json.dumps({
    "name": "probe", "version": "1.0.0",
    "scripts": {"test:hold": "touch \"$PROBE.started\"; until [ -e \"$PROBE.end\" ]; do sleep 0.05; done"},
  }))
  # The real tool, on a container that always has room; it says when it is asked.
  tool = hooked_checkout / "backend" / "scripts" / "heavy_test_admission.py"
  tool.parent.mkdir(parents=True)
  tool.write_text(
    f"import os, sys; sys.path.insert(0, {str(SCRIPT.parent)!r})\n"
    "import heavy_test_admission as real\n"
    "room = lambda: real.Capacity(cpu_workers=8, limit_bytes=64 * real.GIB, working_set_bytes=0)\n"
    "open(os.environ['PROBE'] + '.asked', 'a').close()\n"
    "sys.exit(real.main(sys.argv[1:], measure=room))\n"
  )

  def start(name):
    return subprocess.Popen(
      ["bash", "scripts/wt-npm.sh", "run", "-s", "test:hold"], cwd=hooked_checkout,
      env={**os.environ, "PROBE": str(tmp_path / name)},
      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

  def recorded():
    return {int(record.name.partition("-")[0]) for record in (tmp_path / "ledger.lock.runs").glob("*-*")}

  first = start("first")
  runs = [first]
  try:
    _until((tmp_path / "first.started").exists)
    runs.append(second := start("second"))
    _until((tmp_path / "second.asked").exists)
    time.sleep(1)  # it is measured within milliseconds unless it waits its turn
    assert recorded() == {first.pid}

    (tmp_path / "first.end").touch()
    _until((tmp_path / "second.started").exists)
    assert second.pid in recorded()
    (tmp_path / "second.end").touch()
    assert [run.wait(timeout=60) for run in runs] == [0, 0]
  finally:
    for name in ("first", "second"):
      (tmp_path / f"{name}.end").touch()
    for run in runs:
      run.wait(timeout=60)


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
