"""Hermetic contracts for the opt-in disposable real-release replay harness."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

import pytest
import yaml

from app.manifest_contract import job_interpreter, validate_setup

ROOT = Path(__file__).parents[2]
HARNESS = ROOT / "scripts/test-host-helper.sh"
FIXTURE = ROOT / "scripts/fixtures/release-replay"


@pytest.mark.parametrize("previous,target", [
  ("main", "b" * 40), ("a" * 40, "b" * 40 + '\"'), ("a" * 40, "a" * 40),
])
def test_invalid_release_inputs_stop_before_any_host_command(tmp_path, previous, target):
  # No tools on PATH: an accidental earlier host command would be observable.
  result = subprocess.run(["/bin/bash", str(HARNESS), previous, target],
                          env={"PATH": str(tmp_path)}, capture_output=True, text=True)
  assert result.returncode == 2
  assert result.stderr.strip() == "two distinct full release SHAs are required"


def test_a_malformed_image_digest_stops_before_any_host_command(tmp_path):
  for name in ("MOBIUS_PREVIOUS_DIGEST", "MOBIUS_TARGET_DIGEST"):
    result = subprocess.run(["/bin/bash", str(HARNESS), "a" * 40, "b" * 40],
                            env={"PATH": str(tmp_path), name: "sha256:short; id"},
                            capture_output=True, text=True)
    assert result.returncode == 2
    assert result.stderr.strip() == "an image digest must be sha256: and 64 hex digits"


def _runs_digest(tmp_path, pulled_as: str, wanted: str) -> subprocess.CompletedProcess:
  """The real digest-binding region of the harness, with a recorded fake Docker."""
  source = HARNESS.read_text()
  start = source.index("# BEGIN IMAGE DIGEST BINDING\n")
  region = source[start:source.index("# END IMAGE DIGEST BINDING\n", start)]
  script = f"""set -euo pipefail
IMAGE=ghcr.io/mobius-os/mobius
fail() {{ printf 'FAIL %s\\n' "$*" >&2; exit 1; }}
app_container() {{ echo cid-of-the-running-app; }}
docker() {{
  case "$*" in
    "inspect -f {{{{.Image}}}} cid-of-the-running-app") echo sha256:image-id ;;
    "image inspect -f {{{{range .RepoDigests}}}}{{{{println .}}}}{{{{end}}}} sha256:image-id") printf '%s' "$PULLED_AS" ;;
    *) echo "unexpected docker $*" >&2; return 99 ;;
  esac
}}
{region}
runs_digest "$WANTED" target
echo BOUND
"""
  # No tools on PATH: the binding reads only what Docker recorded at the pull.
  return subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True,
                        env={"PATH": str(tmp_path), "PULLED_AS": pulled_as, "WANTED": wanted})


def test_a_digest_bound_proof_requires_the_manifest_the_running_image_was_pulled_as(tmp_path):
  image = "ghcr.io/mobius-os/mobius"
  built, rebuilt = "sha256:" + "1" * 64, "sha256:" + "2" * 64
  ran = _runs_digest(tmp_path, f"{image}@{built}\n", built)
  assert ran.returncode == 0 and ran.stdout == "BOUND\n", ran.stderr
  # The sha tag was rebuilt before the launcher pulled it.
  ran = _runs_digest(tmp_path, f"{image}@{rebuilt}\n", built)
  assert ran.returncode == 1 and "BOUND" not in ran.stdout
  assert ran.stderr == f"FAIL the target release runs an image pulled as {image}@{rebuilt}, not {image}@{built}\n"
  # Another repository's copy of the same digest, a prefix, or no pull at all is no proof.
  for pulled_as in (f"ghcr.io/elsewhere/mobius@{built}\n", f"{image}@{built}0\n", ""):
    assert _runs_digest(tmp_path, pulled_as, built).returncode == 1
  # An image pulled under several manifests is bound when one of them matches.
  assert _runs_digest(tmp_path, f"{image}@{rebuilt}\n{image}@{built}\n", built).returncode == 0


def _seed_image(tmp_path, previous_digest: str) -> str:
  """The real seed-image region of the harness: what the previous release starts from."""
  source = HARNESS.read_text()
  start = source.index("# BEGIN SEED IMAGE\n")
  region = source[start:source.index("# END SEED IMAGE\n", start)]
  script = f"""set -euo pipefail
IMAGE=ghcr.io/mobius-os/mobius
PREVIOUS={"a" * 40}
{region}
printf '%s' "$SEED_IMAGE"
"""
  ran = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, check=True,
                       env={"PATH": str(tmp_path), "PREVIOUS_DIGEST": previous_digest})
  return ran.stdout


def test_a_published_previous_release_starts_from_its_recorded_manifest_not_its_sha_tag(tmp_path):
  image, recorded = "ghcr.io/mobius-os/mobius", "sha256:" + "1" * 64
  # A rebuild can move the sha tag of a released commit; the digest still names the release.
  assert _seed_image(tmp_path, recorded) == f"{image}@{recorded}"
  # Main, and stable before its first release, have no recorded image to start from.
  assert _seed_image(tmp_path, "") == f"{image}:sha-{'a' * 40}"


def test_every_start_of_the_previous_release_uses_the_one_seed_image():
  source = HARNESS.read_text()
  # Compose reuses the image it is told to run without pulling it again, so a
  # second name for the previous release would miss the image that was started.
  assert 'MOBIUS_IMAGE="$IMAGE:sha-$PREVIOUS"' not in source
  started = source.index('echo "1. the previous release runs as an owner deploys it"')
  assert source.index('MOBIUS_IMAGE="$SEED_IMAGE" docker compose --env-file "$ENV_FILE" \\\n  up -d --no-build --no-deps app', started) > started
  assert source.count('MOBIUS_IMAGE="$SEED_IMAGE"') == 4


def test_the_digest_binding_covers_both_releases_and_is_never_vacuous():
  source = HARNESS.read_text()
  # The previous release is bound once it runs, the target right after the
  # launcher replaced the container with it.
  healthy = source.index('|| fail "the previous release did not become healthy"')
  assert healthy < source.index('[[ -z $PREVIOUS_DIGEST ]] || runs_digest "$PREVIOUS_DIGEST" previous')
  replaced = source.index('replaced_with "$TARGET"\n[[ -z $TARGET_DIGEST ]] || runs_digest "$TARGET_DIGEST" target')
  assert source.index('echo "3. the app requests the target release"') < replaced
  # A previous release without the launcher proves nothing about any image.
  skipped = source.index("predates the launcher; nothing to prove yet")
  assert source.index("a digest-bound proof requires a previous release with the launcher") < skipped


def test_replay_fixture_is_an_accepted_setup_declaration():
  manifest = json.loads((FIXTURE / "mobius.json").read_text())
  validate_setup(manifest)
  for step in manifest["setup"]["steps"]:
    assert job_interpreter((FIXTURE / step).read_bytes())


@pytest.mark.parametrize("version_ok", [True, False])
def test_python_fixture_check_never_installs_packages(tmp_path, version_ok):
  python = tmp_path / "python3"
  python.write_text(f"#!/bin/sh\nexit {0 if version_ok else 1}\n")
  python.chmod(0o755)
  result = subprocess.run(["/bin/sh", str(FIXTURE / "restore-python.sh"), "check"],
                          env={"PATH": str(tmp_path)}, capture_output=True, text=True)
  assert result.returncode == (0 if version_ok else 1)
  assert not result.stderr


def test_python_fixture_apply_uses_only_the_pinned_package(tmp_path):
  sudo = tmp_path / "sudo"
  sudo.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
  sudo.chmod(0o755)
  result = subprocess.run(["/bin/sh", str(FIXTURE / "restore-python.sh"), "apply"],
                          env={"PATH": str(tmp_path)}, capture_output=True, text=True, check=True)
  assert result.stdout.splitlines() == [
    "-n", "python3", "-m", "pip", "install", "--no-cache-dir", "pyfiglet==1.0.4",
  ]


def test_replay_is_manual_opt_in_on_a_disposable_hosted_runner():
  # BaseLoader leaves GitHub's `on` key as a string (rather than YAML 1.1 bool).
  workflow = yaml.load((ROOT / ".github/workflows/test.yml").read_text(), Loader=yaml.BaseLoader)
  option = workflow["on"]["workflow_dispatch"]["inputs"]["release_replay"]
  assert option["type"] == "boolean" and option["default"] == "false"
  job = workflow["jobs"]["release-replay"]
  assert job["if"] == "github.event_name == 'workflow_dispatch' && inputs.release_replay"
  assert job["runs-on"] == "ubuntu-24.04"
  assert job["timeout-minutes"] == "60"
  assert workflow["permissions"] == {"contents": "read"}
  assert job["steps"][0]["with"]["persist-credentials"] == "false"
  step = job["steps"][1]
  for sha in step["env"].values():
    assert re.fullmatch("[0-9a-f]{40}", sha)
  assert "MOBIUS_RELEASE_REPLAY=1" in step["run"]


def test_replay_keeps_image_and_source_proof_and_no_postboot_manual_install():
  source = HARNESS.read_text()
  # The required source is prepared through the existing review boundary.
  assert source.index("pu.platform_update_preview") < source.index('nonce=$(queue "$TARGET")')
  assert 'pu.prepare_reviewed_update(**plan)' in source
  assert 'assert not prepared["requires_image"]' in source
  after = source.split('replaced_with "$TARGET"', 1)[1]
  assert "merge-base" in after and 'version["served_sha"]' in after
  assert ".platform-prepared-update.json" in after
  assert "apt-get" not in after and "pip install" not in after
  assert "restore-python.sh apply" not in after and "setup/rerun" not in after.replace(
    "# Never call setup/rerun here: startup alone must restore the declarations.", "")
  assert 'target_revision=$(revision_of "$TARGET")' in source
  assert "target_revision > seeded" in source
  assert '/etc/mobius-rebuild' in source
  assert '/var/lib/mobius-rebuild' in source
  assert 'mobius-rebuild-reconcile.service' in source
  assert 'active["sha256"] == sys.argv[1]' in source


def test_embedded_python_and_shell_are_syntactically_valid():
  subprocess.run(["bash", "-n", str(HARNESS)], check=True)
  subprocess.run(["sh", "-n", str(FIXTURE / "restore-python.sh")], check=True)
  source = HARNESS.read_text()
  for label in ("SOURCE", "VERIFY", "WORKER_VERIFY"):
    body = source.split("<<'" + label + "'\n", 1)[1].split("\n" + label, 1)[0]
    compile(body, str(HARNESS) + ":" + label, "exec")
