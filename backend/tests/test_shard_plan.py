"""MOBIUS_TEST_SHARD skips other slices' files before importing them.

CI runs plain `pytest` once per slice. Planning the slices from the files on
disk lets each job skip the other slices' modules instead of importing the
whole suite to deselect four fifths of it; the plan must match the
assignment made after collection, so every file still runs in one slice.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import conftest

BACKEND = Path(conftest.__file__).resolve().parents[1]


def _config(*args, **options):
  return SimpleNamespace(
    args=[str(arg) for arg in args],
    invocation_params=SimpleNamespace(dir=BACKEND),
    rootpath=BACKEND,
    stash=pytest.Stash(),
    getoption=lambda name, default=None: options.get(name, default),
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
