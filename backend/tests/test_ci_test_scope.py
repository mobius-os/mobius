"""Which test suites a pull request runs (scripts/ci-test-scope.sh)."""
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _scope(*paths):
  result = subprocess.run(
    [str(ROOT / "scripts" / "ci-test-scope.sh")],
    input="".join(f"{path}\n" for path in paths), capture_output=True, text=True,
  )
  assert result.returncode == 0, result.stderr
  answers = dict(line.split("=") for line in result.stdout.splitlines())
  assert set(answers) == {"backend", "frontend", "upgrade", "browser"}
  assert set(answers.values()) <= {"true", "false"}
  return {suite for suite, needed in answers.items() if needed == "true"}


@pytest.mark.parametrize("paths, suites", [
  (["frontend/src/App.jsx"], {"frontend"}),
  # main's queue does not run the browser tests, so a change to them runs here.
  (["frontend/src/App.jsx", "tests/tabs.spec.mjs"], {"frontend", "browser"}),
  (["playwright.config.mjs"], {"backend", "frontend", "browser"}),
  (["backend/tests/test_theme.py"], {"backend"}),
  (["frontend/scripts/test-lib-shard-weights.json"], {"frontend"}),
  (["backend/app/theme.py", "backend/tests/test_theme.py"], {"backend"}),
  (["backend/app/chat_writer.py"], {"backend", "upgrade"}),
  (["frontend/src/App.jsx", "backend/app/theme.py"], {"backend", "frontend"}),
  # The server serves these files and compiles apps with these tools.
  (["frontend/public/mobius-runtime.js"], {"backend", "frontend"}),
  (["frontend/package-lock.json"], {"backend", "frontend"}),
  # Anything not known to belong to one side needs both.
  (["frontend/src/App.jsx", "ARCHITECTURE.md"], {"backend", "frontend"}),
  (["skill/core.md"], {"backend", "frontend"}),
  (["backendish/file.py"], {"backend", "frontend"}),
  ([".github/workflows/test.yml"], {"backend", "frontend", "upgrade", "browser"}),
  (["scripts/ci-test-scope.sh"], {"backend", "frontend", "upgrade", "browser"}),
])
def test_a_suite_is_left_out_only_when_every_file_belongs_to_the_other_side(paths, suites):
  assert _scope(*paths) == suites


@pytest.mark.parametrize("grep_status, paths", [(None, "\n"), (2, "backend/app/theme.py\n")])
def test_an_undecided_scope_reports_failure_and_no_answers(tmp_path, grep_status, paths):
  if grep_status is not None:
    grep = tmp_path / "grep"
    grep.write_text(f"#!/bin/sh\nexit {grep_status}\n")
    grep.chmod(0o755)
  result = subprocess.run(
    [str(ROOT / "scripts" / "ci-test-scope.sh")], input=paths, capture_output=True, text=True,
    env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
  )
  assert result.returncode != 0 and result.stdout == ""


def test_only_a_pull_request_is_scoped_and_an_undecided_scope_runs_everything():
  jobs = yaml.safe_load(
    (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
  )["jobs"]
  # Skipped outside pull requests, `scope` has no outputs there, so the merge
  # queue runs every suite.
  assert jobs["scope"]["if"] == "github.event_name == 'pull_request'"
  suites = {
    "backend-checks": "backend", "backend-tests": "backend",
    "frontend-checks": "frontend", "frontend-lib-tests": "frontend",
    "upgrade-path": "upgrade",
  }
  for name, output in suites.items():
    assert jobs[name]["needs"] == "scope"
    assert jobs[name]["if"] == f"${{{{ !cancelled() && needs.scope.outputs.{output} != 'false' }}}}"
  # main's queue leaves the browser suite to the daily run; stable's does not.
  assert jobs["e2e-tests"]["needs"] == "scope"
  assert jobs["e2e-tests"]["if"] == (
    "${{ !cancelled() && needs.scope.outputs.browser != 'false' "
    "&& github.event.merge_group.base_ref != 'refs/heads/main' }}"
  )
  # The required checks still run, and fail, when one of their jobs did not.
  for name, output in {"backend": "backend", "frontend-unit": "frontend"}.items():
    assert "scope" in jobs[name]["needs"]
    assert jobs[name]["if"] == f"${{{{ always() && needs.scope.outputs.{output} != 'false' }}}}"
