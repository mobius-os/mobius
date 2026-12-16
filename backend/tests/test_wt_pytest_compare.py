"""`scripts/wt-pytest-compare.py` separates new test failures from old ones.

A failing local suite used to leave the agent guessing whether its change or
an earlier commit broke a test. The comparer reruns only the failures on a
temporary checkout of the base revision through the same runner, sorts them
into newly broken / already broken / skipped / never ran, and always removes
that checkout again.
"""

import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load():
  spec = importlib.util.spec_from_file_location(
    "wt_pytest_compare_under_test", SCRIPTS / "wt-pytest-compare.py")
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


compare = _load()

# Stands in for wt-pytest.sh: reports the outcomes the checked-out revision
# declares in backend/fake_outcomes.json, honouring the only-these-ids filter
# the comparer hands the base run, and records how it was called.
FAKE_RUNNER = """#!{python}
import json, os, pathlib, sys
root = pathlib.Path.cwd()
setup_failure = root / "backend/fake_setup_exit"
if setup_failure.exists():
  print("wt-pytest: setup failed before pytest")
  sys.exit(int(setup_failure.read_text()))
declared = json.loads((root / "backend/fake_outcomes.json").read_text())
only = os.environ.get("MOBIUS_TEST_ONLY_NODEIDS_FILE")
if only:
  wanted = set(json.loads(pathlib.Path(only).read_text()))
  declared = {{k: v for k, v in declared.items() if k in wanted}}
with open(os.environ["FAKE_RUNNER_CALLS"], "a") as calls:
  calls.write(json.dumps({{"cwd": str(root), "args": sys.argv[1:],
                          "only": bool(only),
                          "plugins": os.environ.get("PYTEST_PLUGINS")}}) + "\\n")
pathlib.Path(os.environ["MOBIUS_TEST_OUTCOMES_FILE"]).write_text(json.dumps(
  {{"outcomes": declared, "collected_files": ["tests/test_a.py"]}}))
sys.exit(1 if any(v in ("failed", "error") for v in declared.values()) else 0)
"""


def _git(repo, *args):
  return subprocess.run(["git", "-C", str(repo), *args], check=True,
                        capture_output=True, text=True).stdout.strip()


def _commit(repo, outcomes, files, message, setup_exit=None):
  marker = repo / "backend" / "fake_setup_exit"
  if setup_exit is None:
    marker.unlink(missing_ok=True)
  else:
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(str(setup_exit))
  for path in files:
    target = repo / "backend" / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("def test_placeholder():\n  pass\n")
  (repo / "backend" / "fake_outcomes.json").write_text(json.dumps(outcomes))
  _git(repo, "add", "-A")
  _git(repo, "commit", "-qm", message)
  return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def setup(tmp_path, monkeypatch):
  repo = tmp_path / "repo"
  repo.mkdir()
  _git(repo, "init", "-q")
  _git(repo, "config", "user.email", "t@example.com")
  _git(repo, "config", "user.name", "t")
  runner = tmp_path / "fake-wt-pytest"
  runner.write_text(FAKE_RUNNER.format(python=sys.executable))
  runner.chmod(0o755)
  scratch = tmp_path / "scratch"
  scratch.mkdir()
  calls = tmp_path / "calls.jsonl"
  monkeypatch.setenv("MOBIUS_WT_PYTEST", str(runner))
  monkeypatch.setenv("FAKE_RUNNER_CALLS", str(calls))
  monkeypatch.setattr(compare, "SCRATCH_PARENT", str(scratch))
  monkeypatch.setattr(compare, "SPACE_RESERVE_BYTES", 0)
  return repo, scratch, calls


A = "tests/test_a.py::"


def test_failures_are_sorted_against_the_base_revision(setup):
  repo, scratch, calls = setup
  base = _commit(repo, {
    A + "test_regressed": "passed", A + "test_old": "failed",
    A + "test_skipped": "skipped", A + "test_fine": "passed",
  }, ["tests/test_a.py"], "base")
  _commit(repo, {
    A + "test_regressed": "failed", A + "test_old": "failed",
    A + "test_skipped": "error", A + "test_fine": "passed",
    A + "test_added": "failed", "tests/test_b.py::test_new_file": "failed",
  }, ["tests/test_a.py", "tests/test_b.py"], "head")

  report = compare.compare(repo, base, ["tests/test_a.py", "-q"])

  ids = {name: [e["id"] for e in entries] for name, entries in report["groups"].items()}
  assert ids["newly_broken"] == [A + "test_regressed"]
  assert ids["already_broken"] == [A + "test_old"]
  assert ids["skipped"] == [A + "test_skipped"]
  assert ids["never_ran"] == [A + "test_added", "tests/test_b.py::test_new_file"]
  reasons = {e["id"]: e["reason"] for e in report["groups"]["never_ran"]}
  assert reasons["tests/test_b.py::test_new_file"] == "test file absent at base"
  assert report["base"]["sha"] == base
  assert report["environment"]["same_requirements.lock"] is None
  assert compare.exit_status(report) == compare.EXIT_REGRESSION

  head_call, base_call = [json.loads(line) for line in calls.read_text().splitlines()]
  assert head_call["args"] == ["tests/test_a.py", "-q"] and not head_call["only"]
  # Only the failing test's file that exists at the base is rerun there.
  assert base_call["args"] == [
    "tests/test_a.py", "-q", "--continue-on-collection-errors"]
  assert base_call["only"]
  assert base_call["plugins"] == "mobius_test_outcomes"
  assert base_call["cwd"] != str(repo)
  # The temporary base checkout and its scratch are gone afterwards.
  assert not Path(base_call["cwd"]).exists()
  assert list(scratch.iterdir()) == []
  assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_only_old_failures_exit_clear(setup):
  repo, _, _ = setup
  base = _commit(repo, {A + "test_old": "failed"}, ["tests/test_a.py"], "base")
  _commit(repo, {A + "test_old": "error"}, ["tests/test_a.py"], "head")

  report = compare.compare(repo, base, ["tests/test_a.py"])

  assert [e["id"] for e in report["groups"]["already_broken"]] == [A + "test_old"]
  assert compare.exit_status(report) == compare.EXIT_CLEAR


def test_no_head_failure_never_creates_a_base_checkout(setup):
  repo, _, calls = setup
  base = _commit(repo, {A + "test_ok": "passed"}, ["tests/test_a.py"], "base")

  report = compare.compare(repo, base, ["tests/test_a.py"])

  assert not any(report["groups"].values())
  assert len(calls.read_text().splitlines()) == 1


def test_insufficient_space_refuses_before_checking_out(setup, monkeypatch):
  repo, scratch, calls = setup
  base = _commit(repo, {A + "test_x": "passed"}, ["tests/test_a.py"], "base")
  _commit(repo, {A + "test_x": "failed"}, ["tests/test_a.py"], "head")
  monkeypatch.setattr(compare, "SPACE_RESERVE_BYTES", 1 << 60)

  with pytest.raises(compare.Refused, match="MiB free"):
    compare.compare(repo, base, ["tests/test_a.py"])

  assert len(calls.read_text().splitlines()) == 1
  assert list(scratch.iterdir()) == []
  assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_outcome_plugin_records_outcomes_and_runs_only_named_tests(tmp_path):
  tests = tmp_path / "suite"
  tests.mkdir()
  (tests / "test_sample.py").write_text(
    "import pytest\n"
    "def test_pass(): pass\n"
    "def test_fail(): assert False\n"
    "@pytest.fixture\n"
    "def broken():\n  raise RuntimeError\n"
    "def test_setup_error(broken): pass\n"
    "@pytest.mark.skip\n"
    "def test_skip(): pass\n"
    "@pytest.mark.xfail\n"
    "def test_xfail(): assert False\n")
  (tests / "test_broken_import.py").write_text("import no_such_module_here\n")
  env = {**os.environ, "PYTEST_PLUGINS": "mobius_test_outcomes",
         "PYTHONPATH": str(SCRIPTS / "pytest-plugins"),
         "MOBIUS_TEST_OUTCOMES_FILE": str(tmp_path / "all.json")}
  env.pop("MOBIUS_TEST_ONLY_NODEIDS_FILE", None)
  cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "--continue-on-collection-errors", "--rootdir", str(tmp_path), "suite"]

  subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, check=False)
  recorded = json.loads((tmp_path / "all.json").read_text())

  assert recorded["outcomes"] == {
    "suite/test_sample.py::test_pass": "passed",
    "suite/test_sample.py::test_fail": "failed",
    "suite/test_sample.py::test_setup_error": "error",
    "suite/test_sample.py::test_skip": "skipped",
    "suite/test_sample.py::test_xfail": "xfailed",
    "suite/test_broken_import.py": "collection_error",
  }

  only = tmp_path / "only.json"
  only.write_text(json.dumps(["suite/test_sample.py::test_fail"]))
  env.update(MOBIUS_TEST_ONLY_NODEIDS_FILE=str(only),
             MOBIUS_TEST_OUTCOMES_FILE=str(tmp_path / "only-out.json"))
  subprocess.run([*cmd[:-1], "suite/test_sample.py"], cwd=tmp_path, env=env,
                 capture_output=True, check=False)
  recorded = json.loads((tmp_path / "only-out.json").read_text())

  assert recorded["outcomes"] == {"suite/test_sample.py::test_fail": "failed"}
  assert recorded["collected_files"] == ["suite/test_sample.py"]


def test_a_base_run_without_a_pytest_result_is_never_ran_with_its_output(setup):
  repo, _, _ = setup
  base = _commit(repo, {A + "test_x": "passed"}, ["tests/test_a.py"], "base",
                 setup_exit=1)
  _commit(repo, {A + "test_x": "failed"}, ["tests/test_a.py"], "head")

  report = compare.compare(repo, base, ["tests/test_a.py"])

  [entry] = report["groups"]["never_ran"]
  assert entry["reason"] == "base run ended without a pytest result (exit 1)"
  assert "wt-pytest: setup failed before pytest" in report["base"]["log_tail"]
  assert compare.exit_status(report) == compare.EXIT_REGRESSION


def test_a_refused_base_run_exits_not_now(setup):
  repo, _, _ = setup
  base = _commit(repo, {A + "test_x": "passed"}, ["tests/test_a.py"], "base",
                 setup_exit=75)
  _commit(repo, {A + "test_x": "failed"}, ["tests/test_a.py"], "head")

  report = compare.compare(repo, base, ["tests/test_a.py"])

  assert report["groups"]["never_ran"][0]["reason"].startswith("base run refused")
  assert compare.exit_status(report) == compare.EXIT_REFUSED


def test_a_head_run_without_a_pytest_result_is_an_error(setup):
  repo, scratch, _ = setup
  base = _commit(repo, {A + "test_x": "passed"}, ["tests/test_a.py"], "base")
  _commit(repo, {A + "test_x": "passed"}, ["tests/test_a.py"], "head",
          setup_exit=1)

  with pytest.raises(RuntimeError, match="without a pytest result"):
    compare.compare(repo, base, ["tests/test_a.py"])
  assert list(scratch.iterdir()) == []


def test_an_interrupted_run_stops_the_runner_group_so_its_cleanup_runs(tmp_path):
  # Like wt-pytest.sh: bash runs its EXIT trap only after its foreground
  # child (pytest there, a sleeping Python here) has ended.
  runner = tmp_path / "runner"
  runner.write_text(
    "#!/bin/bash\n"
    "trap 'echo cleaned > \"$MARK\"' EXIT\n"
    "trap 'exit 143' TERM\n"
    f"{sys.executable} -c 'import os, time; "
    "open(os.environ[\"CHILD\"], \"w\").write(str(os.getpid())); time.sleep(120)'\n")
  runner.chmod(0o755)
  mark, child, scratch = tmp_path / "mark", tmp_path / "child", tmp_path / "scratch"
  scratch.mkdir()
  driver = (
    "import importlib.util, pathlib, sys\n"
    f"spec = importlib.util.spec_from_file_location('c', {str(SCRIPTS / 'wt-pytest-compare.py')!r})\n"
    "c = importlib.util.module_from_spec(spec); spec.loader.exec_module(c)\n"
    "c.exit_on_signals()\n"
    f"c.run_suite(pathlib.Path({str(tmp_path)!r}), [], pathlib.Path({str(scratch)!r}), 'head')\n")
  env = {**os.environ, "MOBIUS_WT_PYTEST": str(runner), "MARK": str(mark),
         "CHILD": str(child)}
  proc = subprocess.Popen([sys.executable, "-c", driver], env=env)
  try:
    deadline = time.monotonic() + 30
    while not (child.exists() and child.read_text()) and time.monotonic() < deadline:
      time.sleep(0.05)
    assert child.exists(), "the runner never started its child"
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=30) == 128 + signal.SIGTERM
  finally:
    proc.kill()

  assert mark.read_text() == "cleaned\n"
  with pytest.raises(ProcessLookupError):
    os.kill(int(child.read_text()), 0)

