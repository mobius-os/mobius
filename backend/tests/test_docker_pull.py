"""Checks that pull an image survive a passing registry failure."""

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts" / "docker-pull.sh"


@pytest.mark.parametrize("failures, exit_code, pulls", [
  (0, 0, 1),
  (2, 0, 3),
  (9, 1, 3),
])
def test_a_failed_pull_is_tried_again_until_the_waits_run_out(
  tmp_path, failures, exit_code, pulls,
):
  log = tmp_path / "pulls"
  docker = tmp_path / "docker"
  docker.write_text(
    "#!/usr/bin/env bash\n"
    f'echo "$*" >> "{log}"\n'
    f'[ "$(wc -l < "{log}")" -gt {failures} ]\n',
    encoding="utf-8",
  )
  docker.chmod(0o755)

  result = subprocess.run(
    [str(HELPER), "-q", "example.test/image:tag"],
    env={
      **os.environ,
      "PATH": f"{tmp_path}:{os.environ['PATH']}",
      "MOBIUS_DOCKER_PULL_WAITS": "0 0",
    },
    capture_output=True, text=True,
  )

  assert result.returncode == exit_code, result.stderr
  assert log.read_text(encoding="utf-8").splitlines() == [
    "pull -q example.test/image:tag",
  ] * pulls


def test_no_check_calls_docker_pull_directly():
  workflows = ROOT / ".github" / "workflows"
  files = [workflows / "test.yml", workflows / "browser-tests.yml"]
  files += sorted((ROOT / "scripts").glob("test-*.sh"))
  direct = [
    f"{path.name}: {line.strip()}"
    for path in files
    for line in path.read_text(encoding="utf-8").splitlines()
    if re.match(r"\s*docker pull\b", line)
  ]
  assert direct == []
