"""Build-time contract for the shell-owned production cutover loop."""

import re
import subprocess
from pathlib import Path


SCRIPT = Path(__file__).parents[2] / "scripts" / "deploy-prod.sh"


def test_cutover_calls_named_probe_functions_without_eval():
  source = SCRIPT.read_text(encoding="utf-8")

  assert 'eval "$probe"' not in source
  assert 'eval "$diagnostic"' not in source
  assert 'code=$("$probe")' in source
  assert 'wait_for_cutover \\\n  "health_code"' in source
  assert 'wait_for_cutover "ready_code"' in source


def test_prod_replacement_uses_exact_chat_handoff_and_rollback_receipt():
  source = SCRIPT.read_text(encoding="utf-8")

  assert "external-cutover-v1" in source
  assert 'cutover_ledger open-cutover "$CUTOVER_ID"' in source
  assert 'prepare-container-cutover.py "$CUTOVER_ID"' in source
  assert 'cutover_ledger accept-cutover "$CUTOVER_ID"' in source
  assert source.index("prepare_chat_cutover") < source.index(
    'docker compose "${COMPOSE_ARGS[@]}" up -d "${recreate_args[@]}" app'
  )
  assert 'cutover_ledger rearm-cutover "$CUTOVER_ID"' in source
  assert 'cutover_ledger finalize-cutover "$CUTOVER_ID"' in source
  assert "attempt_rollback || true" in source


def test_same_image_compose_recreation_is_inside_the_exact_handoff_gate():
  source = SCRIPT.read_text(encoding="utf-8")

  assert 'RUNNING_CONFIG_HASH=$(' in source
  assert 'config --hash app' in source
  assert 'compose_recreation_needed "$TARGET_IMAGE"' in source
  assert source.index('compose_recreation_needed "$TARGET_IMAGE"') < source.index(
    'docker compose "${COMPOSE_ARGS[@]}" up -d "${recreate_args[@]}" app'
  )
  assert 'recreate_args=(--force-recreate)' in source


def _drain_argv(tmp_path, docker_env: str | None) -> str:
  """Run the script's real drain function against a fake `docker` that prints
  its argv. `docker_env` is the container's env listing (None: inspect fails)."""
  source = SCRIPT.read_text(encoding="utf-8")
  functions = "".join(
    re.search(rf"^{name}\(\) \{{.*?^\}}\n", source, re.S | re.M).group(0)
    for name in ("agent_root_disabled", "drain_chats_for_cutover")
  )
  fake = tmp_path / "docker"
  fake.write_text(
    '#!/bin/sh\n'
    'if [ "$1" = inspect ]; then\n'
    '  [ -n "$FAKE_ENV_FAILS" ] && exit 1\n'
    '  printf "%s" "$FAKE_ENV"; exit 0\n'
    'fi\n'
    'echo "$@"\n',
    encoding="utf-8",
  )
  fake.chmod(0o755)
  env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "FAKE_ENV": docker_env or ""}
  if docker_env is None:
    env["FAKE_ENV_FAILS"] = "1"
  result = subprocess.run(
    ["bash", "-c", f'CONTAINER=app CUTOVER_ID=c1\n{functions}\ndrain_chats_for_cutover'],
    capture_output=True, text=True, env=env, check=True,
  )
  return result.stdout.strip()


def test_drain_never_runs_agent_writable_code_as_root_when_sudo_is_off(tmp_path):
  for env in ("A=1\nMOBIUS_AGENT_SUDO=0\n", None):
    argv = _drain_argv(tmp_path, env)
    assert argv == (
      "exec -u mobius app python3 -I "
      "/app/platform-baked/backend/scripts/prepare-container-cutover.py c1"
    )


def test_drain_keeps_the_served_script_when_agent_root_is_on(tmp_path):
  for env in ("MOBIUS_AGENT_SUDO=1\n", "A=1\n", ""):
    assert _drain_argv(tmp_path, env) == (
      "exec app python3 /data/platform/backend/scripts/prepare-container-cutover.py c1"
    )
