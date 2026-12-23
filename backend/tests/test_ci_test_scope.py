"""Which required suites a pull request runs (scripts/ci-test-scope.sh)."""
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
  assert set(answers) == {"backend", "frontend", "upgrade"}
  assert set(answers.values()) <= {"true", "false"}
  return {suite for suite, needed in answers.items() if needed == "true"}


@pytest.mark.parametrize("paths, suites", [
  (["frontend/src/App.jsx", "tests/tabs.spec.mjs"], {"frontend"}),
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
  ([".github/workflows/test.yml"], {"backend", "frontend", "upgrade"}),
  (["scripts/ci-test-scope.sh"], {"backend", "frontend", "upgrade"}),
])
def test_a_suite_is_left_out_only_when_every_file_belongs_to_the_other_side(paths, suites):
  assert _scope(*paths) == suites


def test_no_changed_paths_decides_nothing_so_every_suite_runs():
  result = subprocess.run(
    [str(ROOT / "scripts" / "ci-test-scope.sh")], input="", capture_output=True, text=True,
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
  # The required checks still run, and fail, when one of their jobs did not.
  for name, output in {"backend": "backend", "frontend-unit": "frontend"}.items():
    assert "scope" in jobs[name]["needs"]
    assert jobs[name]["if"] == f"${{{{ always() && needs.scope.outputs.{output} != 'false' }}}}"
