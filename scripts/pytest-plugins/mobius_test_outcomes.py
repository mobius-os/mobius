"""Record each test's outcome, and optionally run only named tests.

Loaded through ``PYTEST_PLUGINS=mobius_test_outcomes`` with this directory on
``PYTHONPATH`` by ``scripts/wt-pytest-compare.py``, so it works for any
checked-out revision without that revision knowing about it.

``MOBIUS_TEST_OUTCOMES_FILE``: write ``{"outcomes": {id: outcome},
"collected_files": [...]}`` there at session end. Outcomes are ``passed``,
``failed``, ``error`` (setup or teardown), ``skipped``, ``xfailed`` and
``collection_error`` (keyed by the file). Ids are node ids made relative to the
invocation directory, not pytest's rootdir, so two runs of different revisions
from the same directory agree on them.

``MOBIUS_TEST_ONLY_NODEIDS_FILE``: a JSON list of such ids; every other
collected test is deselected. A file id keeps no tests but still reports
whether that file collects.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

_RANK = {"passed": 0, "xfailed": 1, "skipped": 2, "failed": 3, "error": 4}
_outcomes: dict[str, str] = {}
_collected_files: set[str] = set()
_config = None


def _normalize(nodeid: str) -> str:
  if _config is None:
    return nodeid
  path, sep, rest = nodeid.partition("::")
  absolute = Path(_config.rootpath, path)
  relative = os.path.relpath(absolute, _config.invocation_params.dir)
  return f"{relative}{sep}{rest}"


def pytest_configure(config):
  global _config
  _config = config


def pytest_collection_modifyitems(config, items):
  for item in items:
    _collected_files.add(_normalize(item.nodeid).partition("::")[0])
  only = os.environ.get("MOBIUS_TEST_ONLY_NODEIDS_FILE")
  if not only:
    return
  wanted = set(json.loads(Path(only).read_text(encoding="utf-8")))
  keep, drop = [], []
  for item in items:
    (keep if _normalize(item.nodeid) in wanted else drop).append(item)
  if drop:
    config.hook.pytest_deselected(items=drop)
    items[:] = keep


def pytest_collectreport(report):
  if report.failed:
    _outcomes[_normalize(report.nodeid)] = "collection_error"


def pytest_runtest_logreport(report):
  if report.when == "call":
    if report.skipped:
      outcome = "xfailed" if hasattr(report, "wasxfail") else "skipped"
    else:
      outcome = report.outcome
  elif report.failed:
    outcome = "error"
  elif report.skipped:
    outcome = "skipped"
  else:
    return
  key = _normalize(report.nodeid)
  previous = _outcomes.get(key)
  # A teardown error after a passing call must still read as broken.
  if previous is None or _RANK[outcome] > _RANK.get(previous, -1):
    _outcomes[key] = outcome


def pytest_sessionfinish(session):
  target = os.environ.get("MOBIUS_TEST_OUTCOMES_FILE")
  # An xdist worker forwards its reports to the controller, which writes once.
  if not target or hasattr(session.config, "workerinput"):
    return
  Path(target).write_text(json.dumps({
    "outcomes": _outcomes, "collected_files": sorted(_collected_files),
  }, sort_keys=True), encoding="utf-8")
