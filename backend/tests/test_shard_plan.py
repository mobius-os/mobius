"""MOBIUS_TEST_SHARD skips other slices' files before importing them.

CI runs plain `pytest` once per slice. Planning the slices from the files on
disk lets each job skip the other slices' modules instead of importing the
whole suite to deselect four fifths of it; the plan must match the
assignment made after collection, so every file still runs in one slice.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import conftest

BACKEND = Path(conftest.__file__).resolve().parents[1]


def _config(*args, ini=None, **options):
  settings = {**conftest._SUITE_DISCOVERY, **(ini or {})}

  def getini(name):
    value = settings.get(name, [])
    return list(value) if isinstance(value, tuple) else value

  return SimpleNamespace(
    args=[str(arg) for arg in args],
    invocation_params=SimpleNamespace(dir=BACKEND),
    rootpath=BACKEND,
    stash=pytest.Stash(),
    getoption=lambda name, default=None: options.get(name, default),
    getini=getini,
  )


def test_whole_suite_slices_partition_the_test_files(monkeypatch):
  files = conftest._suite_test_files(BACKEND)
  assert "tests/test_shard_plan.py" in files
  kept = {}
  for index in range(1, 6):
    monkeypatch.setenv("MOBIUS_TEST_SHARD", f"{index}/5")
    config = _config(BACKEND)
    kept[index] = {
      name for name in files
      if not conftest.pytest_ignore_collect(BACKEND / name, config)
    }
    # The import filter keeps exactly the files the post-collection
    # assignment would keep from the whole suite.
    after_collection = conftest._shard_owners(files, 5)
    assert kept[index] == {name for name, slot in after_collection.items() if slot == index}
  assert set().union(*kept.values()) == files
  assert sum(len(names) for names in kept.values()) == len(files)


def test_directories_and_files_outside_tests_are_never_skipped(monkeypatch):
  monkeypatch.setenv("MOBIUS_TEST_SHARD", "2/5")
  config = _config(BACKEND)
  assert conftest.pytest_ignore_collect(BACKEND / "tests", config) is None
  assert conftest.pytest_ignore_collect(BACKEND / "test_app_fixtures.py", config) is None


@pytest.mark.parametrize("args, options", [
  (["tests/test_shard_plan.py"], {}),
  (["tests/test_shard_plan.py::test_unsharded_runs_plan_nothing"], {}),
  (["tests"], {"lf": True}),
  (["tests"], {"ignore": ["tests/test_theme.py"]}),
  # Discovery settings the disk scan cannot follow.
  ([BACKEND], {"override_ini": ["python_files=test_theme.py"]}),
  ([BACKEND], {"override_ini": ["norecursedirs=fixtures"]}),
  ([BACKEND], {"inifilename": "other.ini"}),
  # Settings a config file sets without any command-line flag.
  ([BACKEND], {"ini": {"python_files": ["check_*.py"]}}),
  ([BACKEND], {"ini": {"python_classes": ["Check"]}}),
  ([BACKEND], {"ini": {"python_functions": ["test_contribution_broker_binds_body_and_request_id"]}}),
  ([BACKEND], {"ini": {"norecursedirs": ["fixtures"]}}),
  ([BACKEND], {"ini": {"collect_imported_tests": False}}),
])
def test_narrower_runs_shard_what_they_collected(monkeypatch, args, options):
  monkeypatch.setenv("MOBIUS_TEST_SHARD", "1/5")
  config = _config(*args, **options)
  assert conftest._shard_plan(config) is None
  assert conftest.pytest_ignore_collect(BACKEND / "tests" / "test_theme.py", config) is None


def test_unsharded_runs_plan_nothing(monkeypatch):
  monkeypatch.delenv("MOBIUS_TEST_SHARD", raising=False)
  assert conftest._shard_plan(_config(BACKEND)) is None


def test_planned_run_refuses_a_collected_file_outside_the_plan(monkeypatch):
  monkeypatch.setenv("MOBIUS_TEST_SHARD", "1/5")
  config = _config(BACKEND)
  stray = SimpleNamespace(nodeid="scripts/test_stray.py::test_x")
  with pytest.raises(pytest.UsageError, match="scripts/test_stray.py"):
    conftest.pytest_collection_modifyitems(config, [stray])


def test_a_discovery_override_keeps_the_file_it_collects_in_slice_one(tmp_path):
  # `-o python_files=` collects one file, which the post-collection
  # assignment gives to slice 1; a plan from every file on disk would
  # leave slice 1 empty and run the file in another slice.
  only = "test_shard_plan.py"
  env = {name: value for name, value in os.environ.items()
         if not name.startswith(("PYTEST_", "COV_CORE_"))}
  env.update(MOBIUS_TEST_SHARD="1/5", TMPDIR=str(tmp_path))
  run = subprocess.run(
    [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
     "-p", "no:xdist", "-p", "no:cov", "-o", f"python_files={only}"],
    cwd=BACKEND, env=env, capture_output=True, text=True, check=False)
  collected = {line.split("::", 1)[0] for line in run.stdout.splitlines() if "::" in line}
  assert collected == {f"tests/{only}"}, run.stdout + run.stderr


def _discovery_settings_pytest_loads(directory):
  """The discovery settings a plain `pytest` run in directory reads, config
  file included, reported by a throwaway conftest there."""
  (directory / "conftest.py").write_text(
    "import json\n"
    "def pytest_configure(config):\n"
    "  names = " + repr(list(conftest._SUITE_DISCOVERY)) + "\n"
    "  print('SETTINGS', json.dumps({n: config.getini(n) for n in names}))\n")
  env = {name: value for name, value in os.environ.items()
         if not name.startswith(("PYTEST_", "COV_CORE_"))}
  run = subprocess.run(
    [sys.executable, "-m", "pytest", "--collect-only", "-q", "-s", "-p", "no:cacheprovider",
     "-p", "no:xdist", "-p", "no:cov", "--rootdir", str(directory), str(directory)],
    cwd=directory, env=env, capture_output=True, text=True, check=False)
  line = next((line for line in run.stdout.splitlines() if line.startswith("SETTINGS ")), None)
  assert line, run.stdout + run.stderr
  return json.loads(line.removeprefix("SETTINGS "))


def test_the_plan_assumes_stock_pytest_discovery(tmp_path, monkeypatch):
  # A config file that leaves discovery alone gets the settings the plan
  # assumes, so CI's plain run still plans from the disk scan. (The file
  # also keeps pytest from picking up a config file above tmp_path.)
  (tmp_path / "pytest.ini").write_text("[pytest]\n")
  settings = _discovery_settings_pytest_loads(tmp_path)
  assert {name: tuple(v) if isinstance(v, list) else v for name, v in settings.items()} \
    == conftest._SUITE_DISCOVERY
  monkeypatch.setenv("MOBIUS_TEST_SHARD", "1/5")
  assert conftest._shard_plan(_config(BACKEND, ini=settings)) is not None


def test_a_config_file_narrowing_discovery_shards_what_it_collected(tmp_path, monkeypatch):
  # pytest loads pytest.ini by itself: no -o or -c on the command line.
  (tmp_path / "pytest.ini").write_text(
    "[pytest]\npython_functions = test_contribution_broker_binds_body_and_request_id\n")
  settings = _discovery_settings_pytest_loads(tmp_path)
  assert settings["python_functions"] == ["test_contribution_broker_binds_body_and_request_id"]
  monkeypatch.setenv("MOBIUS_TEST_SHARD", "1/5")
  assert conftest._shard_plan(_config(BACKEND, ini=settings)) is None
