"""Which tests cover an owner's local frontend edits, and how their runs read."""

import json
import subprocess
import time
from pathlib import Path

import pytest

from app import local_change_tests as lt

REPO = Path(__file__).resolve().parents[2]


def _git(repo: Path, *args: str) -> str:
  return subprocess.run(
    ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
  ).stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
  for rel, text in files.items():
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
  _git(repo, "add", "-A")
  _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tree", "--allow-empty")
  return _git(repo, "rev-parse", "HEAD")


_SOURCES = {
  "backend/app/__init__.py": "",
  "frontend/src/components/Reply.jsx": "import Sources from './Sources.jsx'\nexport default Sources\n",
  "frontend/src/components/Sources.jsx": "export default function Sources() {}\n",
  "frontend/src/components/Other.jsx": "export default function Other() {}\n",
  "frontend/src/components/__tests__/reply.test.js": "import Reply from '../Reply.jsx'\n",
  "frontend/src/components/__tests__/loaded.test.js": (
    "const mod = await vite.ssrLoadModule('/src/components/Reply.jsx')\n"
  ),
  "frontend/src/components/__tests__/text.test.js": (
    "readFileSync(new URL('../Sources.jsx', import.meta.url))\n"
  ),
  "frontend/src/components/__tests__/other.test.js": "import Other from '../Other.jsx'\n",
}


@pytest.fixture
def history(tmp_path):
  _git(tmp_path, "init", "-q")
  baseline = _commit(tmp_path, _SOURCES)
  release = _commit(tmp_path, {
    "frontend/src/components/__tests__/added.test.js": "import Reply from '../Reply.jsx'\n",
  })
  return tmp_path, baseline, release


def test_frontend_tests_that_reach_a_changed_file_are_selected(history):
  repo, baseline, release = history
  candidate = _commit(repo, {
    "frontend/src/components/Sources.jsx": "export default function Sources({ groups }) {}\n",
  })
  assert lt.select(repo, release, candidate, baseline).tests == [
    # Through Reply.jsx, by Vite path, and by reading the source as text.
    "frontend/src/components/__tests__/loaded.test.js",
    "frontend/src/components/__tests__/reply.test.js",
    "frontend/src/components/__tests__/text.test.js",
  ]


def test_tests_the_release_added_are_not_selected_without_an_earlier_run(history):
  repo, baseline, release = history
  candidate = _commit(repo, {"frontend/src/components/Reply.jsx": "export default 1\n"})
  selected = lt.select(repo, release, candidate, baseline).tests
  assert "frontend/src/components/__tests__/added.test.js" not in selected
  assert "frontend/src/components/__tests__/reply.test.js" in selected


def test_a_change_outside_frontend_source_selects_no_frontend_tests(history):
  repo, baseline, release = history
  candidate = _commit(repo, {"frontend/README.md": "notes\n"})
  assert lt.select(repo, release, candidate, baseline).tests == []


def test_an_edit_to_a_widely_imported_module_runs_only_the_nearest_tests(history, monkeypatch):
  repo, baseline, release = history
  monkeypatch.setattr(lt, "FRONTEND_TEST_LIMIT", 2)
  candidate = _commit(repo, {
    "frontend/src/components/Sources.jsx": "export default function Sources({ groups }) {}\n",
  })
  selection = lt.select(repo, release, candidate, baseline)
  # text.test.js reads Sources.jsx itself (one hop); reaching Reply.jsx's
  # tests takes two, so the farthest is counted rather than run.
  assert selection.tests == [
    "frontend/src/components/__tests__/loaded.test.js",
    "frontend/src/components/__tests__/text.test.js",
  ]
  assert selection.omitted == 1
  never_run = lt.LocalTestRun(unavailable="not run")
  report = lt.compare(selection.tests, never_run, never_run, omitted=selection.omitted)
  assert report["selection_omitted"] == 1
  assert any("not run (nearest 2 only)" in reason for reason in report["incomplete"])


def test_every_frontend_test_belongs_to_exactly_one_npm_suite():
  suites = lt._frontend_suites(REPO / "frontend")
  assert isinstance(suites, dict), suites
  assert set(suites) == set(lt.FRONTEND_SUITES)
  owners = {}
  for name, (loader, members) in suites.items():
    assert (REPO / "frontend" / loader).is_file()
    for member in members:
      owners.setdefault(member, []).append(name)
  tests = {
    path.relative_to(REPO / "frontend").as_posix()
    for suffix in ("*.test.js", "*.hooktest.js")
    for path in (REPO / "frontend/src").rglob(suffix)
  }
  assert tests == set(owners)
  assert all(len(names) == 1 for names in owners.values())


def _node_report(cases: str, **totals) -> str:
  counts = {"tests": 0, "suites": 0, "pass": 0, "fail": 0, "cancelled": 0,
            "skipped": 0, "todo": 0, **totals}
  comments = "".join(f"<!-- {key} {value} -->" for key, value in counts.items())
  return f'<?xml version="1.0"?><testsuites>{cases}{comments}<!-- duration_ms 1.5 --></testsuites>'


def _case(frontend: Path, name: str, outcome: str = "", classname: str = "test") -> str:
  file = frontend / "src/a.test.js"
  return f'<testcase name="{name}" classname="{classname}" file="{file}">{outcome}</testcase>'


def test_node_report_outcomes_are_keyed_by_file_suite_and_name(tmp_path):
  report = tmp_path / "report.xml"
  report.write_text(_node_report(
    _case(tmp_path, "passes")
    + _case(tmp_path, "fails", '<failure type="testCodeFailure"/>')
    + _case(tmp_path, "skipped", '<skipped type="skipped"/>')
    + _case(tmp_path, "later", '<skipped type="todo"/>')
    + f'<testsuite name="group">{_case(tmp_path, "inner", classname="group")}</testsuite>',
    tests=5, suites=1, **{"pass": 2, "fail": 1, "skipped": 1, "todo": 1},
  ))
  run = lt._read_node_report(report, 1, tmp_path)
  assert run.unavailable is None
  assert run.passed == {
    "frontend/src/a.test.js::test::passes", "frontend/src/a.test.js::group::inner",
  }
  assert run.failed == {"frontend/src/a.test.js::test::fails"}
  assert run.skipped == {"frontend/src/a.test.js::test::skipped", "frontend/src/a.test.js::test::later"}


@pytest.mark.parametrize("cases,totals,exit_code", [
  ("passes", {"tests": 2, "pass": 2}, 0),  # totals disagree with the cases
  ("passes", {"tests": 1, "pass": 1}, 1),  # failing exit without a failed case
  ("passes", {"tests": 1, "pass": 1, "cancelled": 1}, 0),
  ("passes", {"tests": 1, "pass": 1}, 2),  # the runner itself did not finish
])
def test_node_reports_without_complete_evidence_are_unavailable(tmp_path, cases, totals, exit_code):
  report = tmp_path / "report.xml"
  report.write_text(_node_report(_case(tmp_path, cases), **totals))
  assert lt._read_node_report(report, exit_code, tmp_path).unavailable


def _node_run(tmp_path: Path, name: str, cases: str, exit_code: int, **totals):
  report = tmp_path / f"{name}.xml"
  report.write_text(_node_report(cases, **totals))
  return lt._read_node_report(report, exit_code, tmp_path)


def test_a_frontend_file_that_no_longer_loads_fails_the_tests_that_passed_before(tmp_path):
  # node --test reports a file that cannot load as one failure named after it.
  before = _node_run(tmp_path, "before", _case(tmp_path, "uses lib"), 0, tests=1, **{"pass": 1})
  after = _node_run(
    tmp_path, "after", _case(tmp_path, "a.test.js", '<failure type="testCodeFailure"/>'), 1,
    tests=1, fail=1,
  )
  report = lt.compare(["frontend/src/a.test.js"], before, after)
  assert report["status"] == "regression"
  assert report["regressions"] == ["frontend/src/a.test.js::test::uses lib"]


def test_a_new_failure_beside_tests_that_still_ran_is_not_a_load_failure(tmp_path):
  before = _node_run(
    tmp_path, "before", _case(tmp_path, "kept") + _case(tmp_path, "renamed"), 0,
    tests=2, **{"pass": 2},
  )
  after = _node_run(
    tmp_path, "after",
    _case(tmp_path, "kept") + _case(tmp_path, "new name", '<failure type="testCodeFailure"/>'), 1,
    tests=2, **{"pass": 1, "fail": 1},
  )
  report = lt.compare(["frontend/src/a.test.js"], before, after)
  assert report["status"] == "incomplete"
  assert report["regressions"] == []


_FAKE_NPM = """#!/bin/bash
printf '%s\\n' "$@" > "$(dirname "$0")/../args-$$"
for arg in "$@"; do
  case "$arg" in --test-reporter-destination=*) report="${arg#*=}" ;; esac
done
file="$PWD/$(dirname "$0")/../frontend/${@: -1}"
printf '<testsuites><testcase name="t" classname="test" file="%s"/>\
<!-- tests 1 --><!-- pass 1 --><!-- fail 0 --><!-- cancelled 0 -->\
<!-- skipped 0 --><!-- todo 0 --></testsuites>' "$file" > "$report"
"""

_FAKE_NPM_FAIL = """#!/bin/bash
for arg in "$@"; do
  case "$arg" in --test-reporter-destination=*) report="${arg#*=}" ;; esac
done
file="$PWD/$(dirname "$0")/../frontend/${@: -1}"
printf '<testsuites><testcase name="t" classname="test" file="%s"><failure type="x"/></testcase>\
<!-- tests 1 --><!-- pass 0 --><!-- fail 1 --><!-- cancelled 0 -->\
<!-- skipped 0 --><!-- todo 0 --></testsuites>' "$file" > "$report"
exit 1
"""

# node --test attributes an imported test to the shared module where it is
# DEFINED, not the entrypoint that imported and ran it. These report a FIXED
# shared-module path regardless of which entrypoint was passed, so the report's
# ``file`` is never one of the suite's input entrypoints.
_FAKE_NPM_IMPORTED = """#!/bin/bash
for arg in "$@"; do
  case "$arg" in --test-reporter-destination=*) report="${arg#*=}" ;; esac
done
file="$PWD/$(dirname "$0")/../frontend/src/lib/_shared.js"
printf '<testsuites><testcase name="t" classname="test" file="%s"/>\
<!-- tests 1 --><!-- pass 1 --><!-- fail 0 --><!-- cancelled 0 -->\
<!-- skipped 0 --><!-- todo 0 --></testsuites>' "$file" > "$report"
"""

_FAKE_NPM_IMPORTED_FAIL = """#!/bin/bash
for arg in "$@"; do
  case "$arg" in --test-reporter-destination=*) report="${arg#*=}" ;; esac
done
file="$PWD/$(dirname "$0")/../frontend/src/lib/_shared.js"
printf '<testsuites><testcase name="t" classname="test" file="%s"><failure type="x"/></testcase>\
<!-- tests 1 --><!-- pass 0 --><!-- fail 1 --><!-- cancelled 0 -->\
<!-- skipped 0 --><!-- todo 0 --></testsuites>' "$file" > "$report"
exit 1
"""


def test_frontend_tests_run_with_their_own_suites_loader(tmp_path):
  (tmp_path / "scripts").mkdir()
  (tmp_path / "scripts/wt-npm.sh").write_text(_FAKE_NPM)
  frontend = tmp_path / "frontend"
  for rel in ("src/lib/a.test.js", "src/hooks/b.hooktest.js"):
    (frontend / rel).parent.mkdir(parents=True, exist_ok=True)
    (frontend / rel).write_text("")
  (frontend / "package.json").write_text(json.dumps({"scripts": {
    "test:lib": "node --loader=./lib-loader.mjs --test $(find src/lib -name '*.test.js')",
    "test:hooks": "node --loader=./hooks-loader.mjs --test $(find src/hooks -name '*.hooktest.js')",
  }}))

  run = lt.run(tmp_path, ["frontend/src/hooks/b.hooktest.js", "frontend/src/lib/a.test.js"])

  assert run.unavailable is None
  assert run.passed == {
    "frontend/src/lib/a.test.js::test::t", "frontend/src/hooks/b.hooktest.js::test::t",
  }
  invocations = [path.read_text().split("\n") for path in tmp_path.glob("args-*")]
  loaders = {next(arg for arg in args if arg.startswith("--loader=")): args[-2] for args in invocations}
  assert loaders == {
    "--loader=./lib-loader.mjs": "src/lib/a.test.js",
    "--loader=./hooks-loader.mjs": "src/hooks/b.hooktest.js",
  }


def test_frontend_tests_tell_the_runner_this_comparison_reports_skips(tmp_path):
  """A mounted browser test that would skip is counted by compare(), so the runner must not refuse it."""
  (tmp_path / "scripts").mkdir()
  (tmp_path / "scripts/wt-npm.sh").write_text(
    _FAKE_NPM.replace("#!/bin/bash\n", '#!/bin/bash\necho "$MOBIUS_TEST_SKIPS_REPORTED" > "$PWD/skips-reported"\n'))
  frontend = tmp_path / "frontend"
  (frontend / "src/lib").mkdir(parents=True)
  (frontend / "src/lib/a.test.js").write_text("")
  (frontend / "package.json").write_text(json.dumps({"scripts": {
    "test:lib": "node --loader=./lib-loader.mjs --test $(find src/lib -name '*.test.js')",
    "test:hooks": "node --loader=./hooks-loader.mjs --test $(find src/lib -name '*.hooktest.js')",
  }}))

  run = lt.run(tmp_path, ["frontend/src/lib/a.test.js"])

  assert run.unavailable is None
  assert (tmp_path / "skips-reported").read_text() == "1\n"


def _suite_checkout(tmp_path, backend_runner: str) -> Path:
  (tmp_path / "scripts").mkdir()
  (tmp_path / "scripts/wt-npm.sh").write_text(_FAKE_NPM)
  (tmp_path / "scripts/wt-pytest.sh").write_text(backend_runner)
  (tmp_path / "backend/tests").mkdir(parents=True)
  (tmp_path / "backend/tests/test_local.py").touch()
  frontend = tmp_path / "frontend"
  (frontend / "src/lib").mkdir(parents=True)
  (frontend / "src/lib/a.test.js").write_text("")
  (frontend / "package.json").write_text(json.dumps({"scripts": {
    "test:lib": "node --loader=./lib-loader.mjs --test $(find src/lib -name '*.test.js')",
    "test:hooks": "node --loader=./hooks-loader.mjs --test $(find src/lib -name '*.hooktest.js')",
  }}))
  return tmp_path


_TESTS = ["backend/tests/test_local.py", "frontend/src/lib/a.test.js"]


def test_a_hanging_suite_cannot_starve_the_suites_after_it(tmp_path):
  repo = _suite_checkout(tmp_path, "sleep 60\n")
  results = lt.run_suites(repo, _TESTS, deadline=time.monotonic() + 6)
  assert "timed out" in results["backend"].unavailable
  assert results["backend"].seconds < 4.5
  assert results["test:lib"].passed == {"frontend/src/lib/a.test.js::test::t"}


def test_the_baseline_leaves_the_candidate_its_share_of_one_budget(tmp_path):
  repo = _suite_checkout(tmp_path, "sleep 60\n")
  started = time.monotonic()
  results = lt.run_suites(repo, _TESTS, deadline=started + 8, reserve=True)
  # Two suites now and two reserved for later: the hang gets a quarter.
  assert results["backend"].seconds < 3
  assert time.monotonic() - started < 5


def test_suites_left_out_of_a_rerun_are_reported_not_run(tmp_path):
  repo = _suite_checkout(tmp_path, "exit 1\n")
  results = lt.run_suites(
    repo, _TESTS, deadline=time.monotonic() + 30, only={"frontend/src/lib/a.test.js"},
  )
  assert "not rerun" in results["backend"].unavailable
  assert results["test:lib"].passed


def test_rerun_keys_carry_the_passing_suites_input_entrypoints():
  results = {
    "backend": lt.LocalTestRun(
      passed=frozenset({"tests.test_a::test_a"}), inputs=frozenset({"backend"}),
    ),
    "test:lib": lt.LocalTestRun(
      # The passing identity names where the test is DEFINED -- a shared helper
      # module the entrypoint imported, not the entrypoint node --test ran.
      # rerun_keys must carry the entrypoint from inputs, never that path.
      passed=frozenset({"frontend/src/lib/_shared.js::test::t"}),
      inputs=frozenset({"frontend/src/lib/a.test.js"}),
    ),
    "test:hooks": lt.LocalTestRun(
      unavailable="frontend tests produced no report (exit 3)",
      inputs=frozenset({"frontend/src/hooks/b.hooktest.js"}),
    ),
  }
  # The backend sentinel and the passing suite's entrypoint -- not the shared
  # definition path, and nothing from the suite that passed nothing.
  assert lt.rerun_keys(results) == {"backend", "frontend/src/lib/a.test.js"}


def test_a_file_the_candidate_regroups_is_rerun_where_it_now_lives(tmp_path):
  # The file passed under test:lib on the baseline; the candidate's package.json
  # now groups it under test:hooks. Keying the rerun by passing file (not by
  # suite name) reruns it there, so a failure cannot be silently skipped.
  baseline = {"test:lib": lt.LocalTestRun(
    passed=frozenset({"frontend/src/lib/a.test.js::test::t"}),
    inputs=frozenset({"frontend/src/lib/a.test.js"}),
  )}
  only = lt.rerun_keys(baseline)
  assert only == {"frontend/src/lib/a.test.js"}

  repo = _suite_checkout(tmp_path, "exit 1\n")
  (repo / "frontend/package.json").write_text(json.dumps({"scripts": {
    "test:lib": "node --loader=./lib-loader.mjs --test $(find src/lib -name '*.nomatch.js')",
    "test:hooks": "node --loader=./hooks-loader.mjs --test $(find src/lib -name '*.test.js')",
  }}))
  results = lt.run_suites(
    repo, ["frontend/src/lib/a.test.js"], deadline=time.monotonic() + 30, only=only,
  )
  assert results["test:hooks"].passed == {"frontend/src/lib/a.test.js::test::t"}


def test_a_failing_regrouped_candidate_file_is_a_regression_not_incomplete(tmp_path):
  # End to end: the file passed under test:lib on the baseline and the
  # candidate regroups it under test:hooks, where it now FAILS. Keying the
  # rerun by passing file reruns it there, so the comparison reports a
  # regression instead of silently downgrading to incomplete.
  repo = _suite_checkout(tmp_path, "exit 1\n")
  (repo / "scripts/wt-npm.sh").write_text(_FAKE_NPM_FAIL)
  (repo / "frontend/package.json").write_text(json.dumps({"scripts": {
    "test:lib": "node --loader=./lib-loader.mjs --test $(find src/lib -name '*.nomatch.js')",
    "test:hooks": "node --loader=./hooks-loader.mjs --test $(find src/lib -name '*.test.js')",
  }}))
  ident = "frontend/src/lib/a.test.js::test::t"
  baseline = {"test:lib": lt.LocalTestRun(
    passed=frozenset({ident}), inputs=frozenset({"frontend/src/lib/a.test.js"}),
  )}
  candidate = lt.run_suites(
    repo, ["frontend/src/lib/a.test.js"], deadline=time.monotonic() + 30,
    only=lt.rerun_keys(baseline),
  )
  assert candidate["test:hooks"].failed == {ident}
  report = lt.compare(
    ["frontend/src/lib/a.test.js"],
    lt.combine(list(baseline.values())), lt.combine(list(candidate.values())),
  )
  assert report["status"] == "regression"
  assert report["regressions"] == [ident]


def test_an_imported_tests_regression_is_not_skipped_by_its_definition_path(tmp_path):
  # End to end: the entrypoint passes on the baseline but node --test reports
  # its test under the shared module where it is DEFINED. Keying the candidate
  # rerun by that definition path would find it in no suite and skip the
  # entrypoint; carrying the real input entrypoint reruns it and, when it now
  # fails, reports the regression instead of a silent all-clear.
  repo = _suite_checkout(tmp_path, "exit 1\n")
  (repo / "frontend/src/lib/shared.test.js").write_text("")
  (repo / "frontend/package.json").write_text(json.dumps({"scripts": {
    "test:lib": "node --loader=./lib-loader.mjs --test $(find src/lib -name '*.test.js')",
    "test:hooks": "node --loader=./hooks-loader.mjs --test $(find src/lib -name '*.hooktest.js')",
  }}))
  tests = ["frontend/src/lib/shared.test.js"]
  ident = "frontend/src/lib/_shared.js::test::t"

  (repo / "scripts/wt-npm.sh").write_text(_FAKE_NPM_IMPORTED)
  baseline = lt.run_suites(repo, tests, deadline=time.monotonic() + 30, reserve=True)
  # The identity names the shared definition module, not the entrypoint.
  assert baseline["test:lib"].passed == {ident}
  # The carried key is the real input entrypoint, never the definition path.
  only = lt.rerun_keys(baseline)
  assert only == {"frontend/src/lib/shared.test.js"}

  (repo / "scripts/wt-npm.sh").write_text(_FAKE_NPM_IMPORTED_FAIL)
  candidate = lt.run_suites(repo, tests, deadline=time.monotonic() + 30, only=only)
  assert candidate["test:lib"].failed == {ident}
  report = lt.compare(
    tests, lt.combine(list(baseline.values())), lt.combine(list(candidate.values())),
  )
  assert report["status"] == "regression"
  assert report["regressions"] == [ident]


def test_an_unowned_selected_file_does_not_skip_its_runnable_peers(tmp_path):
  # Mixed owned/unowned: two entrypoints pass on the baseline; the candidate
  # lists one under a suite (owned) and drops the other from every suite glob
  # (unowned). The unowned file is reported on its own key as carrying no
  # evidence, and the owned peer still runs -- so its pass-to-fail is reported
  # as a regression rather than lost to the one unowned file.
  (repo := tmp_path / "repo").mkdir()
  (repo / "scripts").mkdir()
  (repo / "scripts/wt-npm.sh").write_text(_FAKE_NPM)
  frontend = repo / "frontend"
  (frontend / "src/lib").mkdir(parents=True)
  (frontend / "src/lib/a.test.js").write_text("")
  (frontend / "src/lib/b.hooktest.js").write_text("")
  (frontend / "package.json").write_text(json.dumps({"scripts": {
    "test:lib": "node --loader=./lib-loader.mjs --test $(find src/lib -name '*.test.js')",
    "test:hooks": "node --loader=./hooks-loader.mjs --test $(find src/lib -name '*.hooktest.js')",
  }}))
  tests = ["frontend/src/lib/a.test.js", "frontend/src/lib/b.hooktest.js"]
  owned = "frontend/src/lib/a.test.js::test::t"
  peer = "frontend/src/lib/b.hooktest.js::test::t"

  baseline = lt.run_suites(repo, tests, deadline=time.monotonic() + 30, reserve=True)
  assert baseline["test:lib"].passed == {owned}
  assert baseline["test:hooks"].passed == {peer}
  only = lt.rerun_keys(baseline)
  assert only == {"frontend/src/lib/a.test.js", "frontend/src/lib/b.hooktest.js"}

  # The candidate keeps a.test.js under test:lib but lists b.hooktest.js nowhere.
  (repo / "scripts/wt-npm.sh").write_text(_FAKE_NPM_FAIL)
  (frontend / "package.json").write_text(json.dumps({"scripts": {
    "test:lib": "node --loader=./lib-loader.mjs --test $(find src/lib -name 'a.test.js')",
    "test:hooks": "node --loader=./hooks-loader.mjs --test $(find src/lib -name 'none.hooktest.js')",
  }}))
  candidate = lt.run_suites(repo, tests, deadline=time.monotonic() + 30, only=only)
  # The owned peer ran and failed; the unowned file is reported on its own key.
  assert candidate["test:lib"].failed == {owned}
  assert "in no suite" in candidate["frontend/src/lib/b.hooktest.js"].unavailable

  report = lt.compare(
    tests, lt.combine(list(baseline.values())), lt.combine(list(candidate.values())),
  )
  assert report["status"] == "regression"
  assert report["regressions"] == [owned]
  assert any("in no suite" in reason for reason in report["incomplete"])


def test_suite_discovery_is_bounded_to_its_budget_share(tmp_path, monkeypatch):
  # Discovery listings must share the one budget like the runs, not spend it
  # all before the runs (and the candidate's reserved half) start. Rather than
  # sleep in a real shell, capture the timeout each listing is actually given.
  repo = _suite_checkout(tmp_path, "exit 1\n")
  timeouts: list[float] = []
  real_run = subprocess.run

  def capture(argv, **kwargs):
    if argv[:2] == ["sh", "-c"]:
      timeouts.append(kwargs.get("timeout"))
    return real_run(argv, **kwargs)

  monkeypatch.setattr(lt.subprocess, "run", capture)
  started = time.monotonic()
  # backend plus two frontend suites, reserved for the candidate: six shares.
  lt.run_suites(repo, _TESTS, deadline=started + 60, reserve=True)
  assert timeouts and all(t is not None and t <= 60 / 6 + 1 for t in timeouts)


def test_frontend_suite_discovery_counts_against_the_budget(tmp_path):
  repo = _suite_checkout(tmp_path, "exit 1\n")
  results = lt.run_suites(repo, _TESTS[1:], deadline=time.monotonic() - 1)
  assert "no time left" in results["frontend"].unavailable


def test_a_rerun_without_frontend_suites_skips_their_discovery(tmp_path):
  repo = _suite_checkout(tmp_path, "exit 1\n")
  (repo / "frontend/package.json").write_text("not json")
  results = lt.run_suites(repo, _TESTS, deadline=time.monotonic() + 30, only={"backend"})
  assert "not rerun" in results["frontend"].unavailable


def test_frontend_evidence_missing_does_not_hide_backend_evidence():
  backend = lt.LocalTestRun(passed=frozenset({"tests.test_a::test_a"}))
  frontend = lt.LocalTestRun(unavailable="frontend tests produced no report (exit 3)")
  before = lt.combine([backend, frontend])
  after = lt.combine([lt.LocalTestRun(failed=frozenset({"tests.test_a::test_a"})), frontend])
  report = lt.compare(["backend/tests/test_a.py", "frontend/src/a.test.js"], before, after)
  assert report["regressions"] == ["tests.test_a::test_a"]
  assert report["status"] == "regression"


def test_a_run_deferred_by_test_admission_is_reported_as_deferred_for_ram(tmp_path):
  (tmp_path / "scripts").mkdir()
  (tmp_path / "scripts/wt-pytest.sh").write_text("exit 75\n")
  run = lt._run_backend(tmp_path, ["tests/test_a.py"], lt.time.monotonic() + 60)
  assert run.unavailable == "local tests deferred for RAM (exit 75)"
