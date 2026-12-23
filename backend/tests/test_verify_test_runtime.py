import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

from app.platform_activation import dependency_fingerprint_paths
from scripts.verify_test_runtime import PLATFORM_ROOT, platform_head, validate_runtime


SHA = "a" * 40
ROOT = Path(__file__).resolve().parents[2]


def _version(**overrides):
  value = {
    "test_runtime": True,
    "sha": SHA,
    "serving_source": "platform",
    "served_sha": SHA,
    "platform_sha": SHA,
    "frontend_source": "platform",
  }
  value.update(overrides)
  return value


def test_exact_ci_checkout_is_healthy():
  assert validate_runtime(_version(), SHA, SHA) == []


def test_local_unstamped_checkout_uses_actual_head():
  assert validate_runtime(_version(sha="unknown"), SHA, "unknown") == []


def test_rejects_baked_or_mismatched_runtime():
  errors = validate_runtime(
    _version(
      sha="b" * 40,
      serving_source="baked",
      served_sha="b" * 40,
      platform_sha=None,
      frontend_source="baked",
    ),
    SHA,
    SHA,
  )
  assert any("serving_source" in error for error in errors)
  assert any("frontend_source" in error for error in errors)
  assert any("served_sha" in error for error in errors)
  assert any("platform_sha" in error for error in errors)
  assert any("sha=" in error for error in errors)


def test_rejects_runtime_without_explicit_test_identity():
  errors = validate_runtime(_version(test_runtime=False), SHA, SHA)
  assert any("test_runtime" in error for error in errors)


def test_rejects_checkout_that_differs_from_ci_sha():
  other = "b" * 40
  errors = validate_runtime(_version(), SHA, other)
  assert any("platform HEAD" in error for error in errors)
  assert any("sha=" in error for error in errors)


def test_healthcheck_marks_only_the_mounted_checkout_safe(monkeypatch):
  captured = {}

  class Result:
    stdout = f"{SHA}\n"

  def fake_run(command, **kwargs):
    captured["command"] = command
    captured["kwargs"] = kwargs
    return Result()

  monkeypatch.setattr(subprocess, "run", fake_run)

  assert platform_head() == SHA
  assert captured["command"] == [
    "git",
    "-c",
    f"safe.directory={PLATFORM_ROOT}",
    "-C",
    str(PLATFORM_ROOT),
    "rev-parse",
    "HEAD",
  ]
  assert captured["kwargs"] == {
    "check": True,
    "capture_output": True,
    "text": True,
    "timeout": 3,
  }


def test_test_compose_pins_runtime_to_mounted_checkout():
  compose = (ROOT / "docker-compose.test.yml").read_text(encoding="utf-8")
  assert "MOBIUS_TEST_RUNTIME=1" in compose
  assert "MOBIUS_TEST_DATABASE_ISOLATED=1" in compose
  assert "MOBIUS_TEST_PLATFORM_SOURCE=/workspace" in compose
  assert "BUILD_SHA=${GITHUB_SHA:-unknown}" in compose
  assert "./:/workspace:ro" in compose
  assert 'python3", "/app/scripts/verify_test_runtime.py"' in compose
  pytest_service = compose.split("\n  pytest:\n", 1)[1].split("\nvolumes:\n", 1)[0]
  assert "\n    init: true\n" in pytest_service


def test_manual_e2e_verifier_requires_explicit_database_isolation():
  verifier = (
    ROOT / "scripts" / "verify-manual-e2e-runtime.py"
  ).read_text(encoding="utf-8")
  assert "MOBIUS_TEST_DATABASE_ISOLATED=1" in verifier
  assert 'env.get("MOBIUS_TEST_DATABASE_ISOLATED")' in verifier


def test_browser_runtime_skips_network_bootstrap_without_relaxing_health():
  compose = (ROOT / "docker-compose.test.yml").read_text(encoding="utf-8")
  app = compose.split("\n  app:\n", 1)[1].split("\n  fake-tandoor:\n", 1)[0]
  assert "- MOEBIUS_SKIP_BOOTSTRAP=1" in app
  assert 'python3", "/app/scripts/verify_test_runtime.py"' in app


def test_test_wrapper_isolates_compose_and_rejects_stale_images():
  wrapper = (ROOT / "scripts" / "test.sh").read_text(encoding="utf-8")
  assert 'TEST_PROJECT="${MOBIUS_TEST_PROJECT:-mobius-test-' in wrapper
  assert 'TEST_IMAGE="${MOBIUS_IMAGE:-mobius-test:ci}"' in wrapper
  assert 'docker compose -p "${TEST_PROJECT}"' in wrapper
  assert "test-image-fingerprint.sh" in wrapper
  assert "the test runner never rebuilds" in wrapper
  dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
  assert "COPY Dockerfile ./test-image-inputs/Dockerfile" not in dockerfile
  shell_deps = (
    "COPY frontend/package.json frontend/package-lock.json* ./shell-src/"
  )
  retained_assets = (
    "mkdir -p /tmp/pdfjs-install",
    "mkdir -p /tmp/katex-install",
  )
  backend_source = "COPY backend/app ./app/"
  backend_scripts = "COPY backend/scripts ./scripts/"
  platform_seed = (
    'git clone --depth 1 "$MOBIUS_PLATFORM_ORIGIN" /app/platform-baked'
  )
  frontend_source = "COPY frontend/ ./shell-src/"
  assert dockerfile.count(backend_source) == 1
  assert dockerfile.count(backend_scripts) == 1
  for asset_stage in retained_assets:
    assert dockerfile.index(shell_deps) < dockerfile.index(asset_stage)
    assert dockerfile.index(asset_stage) < dockerfile.index(frontend_source)
  assert dockerfile.index(frontend_source) < dockerfile.index(platform_seed)
  assert dockerfile.index(platform_seed) < dockerfile.index(backend_source)
  assert (
    '[ "${MOBIUS_USE_LOCAL_PLATFORM_SOURCE:-0}" != "1" ]'
    in dockerfile
  )
  assert 'ARG MOBIUS_LOCAL_PLATFORM_BASE_SHA=unknown' in dockerfile
  assert "FROM scratch AS mobius-local-platform-source" in dockerfile
  assert dockerfile.startswith("# syntax=docker/dockerfile:1\n")
  assert (
    "RUN --mount=type=bind,from=mobius-local-platform-source"
    in dockerfile
  )
  assert "/tmp/mobius-local-platform-source/platform.bundle" in dockerfile
  assert 'git -C /app/platform-baked fetch --no-tags "$_bundle" HEAD' in dockerfile
  assert 'git -C /app/platform-baked checkout --detach' in dockerfile
  assert "COPY . /tmp/mobius-local-platform-source" not in dockerfile
  assert (
    'git -C /app/platform-baked remote set-url origin "$MOBIUS_PLATFORM_ORIGIN"'
    in dockerfile
  )
  compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
  assert "additional_contexts:" in compose
  assert "mobius-local-platform-source:" in compose
  assert "MOBIUS_LOCAL_PLATFORM_CONTEXT:-./.docker/empty-context" in compose
  assert "MOBIUS_USE_LOCAL_PLATFORM_SOURCE:" in compose
  assert "MOBIUS_LOCAL_PLATFORM_SHA:" in compose
  assert "MOBIUS_LOCAL_PLATFORM_BASE_SHA:" in compose
  assert "MOBIUS_LOCAL_PLATFORM_DATE:" in compose
  deploy = (ROOT / "scripts" / "deploy-prod.sh").read_text(encoding="utf-8")
  assert "MOBIUS_USE_LOCAL_PLATFORM_SOURCE=1 requires a clean" in deploy
  assert 'export MOBIUS_LOCAL_PLATFORM_SHA="$_sha"' in deploy
  assert 'bundle create "$LOCAL_SOURCE_CONTEXT/platform.bundle"' in deploy
  assert 'export MOBIUS_LOCAL_PLATFORM_CONTEXT="$LOCAL_SOURCE_CONTEXT"' in deploy


def test_local_platform_bundle_preserves_source_deletions(tmp_path):
  def git(repo, *args):
    return subprocess.run(
      ["git", "-C", str(repo), *args],
      check=True,
      capture_output=True,
      text=True,
    ).stdout.strip()

  public = tmp_path / "public"
  public.mkdir()
  git(public, "init", "-b", "main")
  git(public, "config", "user.name", "Test")
  git(public, "config", "user.email", "test@example.com")
  (public / "kept.txt").write_text("base\n", encoding="utf-8")
  (public / "deleted.txt").write_text("remove me\n", encoding="utf-8")
  git(public, "add", ".")
  git(public, "commit", "-m", "base")
  base_sha = git(public, "rev-parse", "HEAD")

  local = tmp_path / "local"
  subprocess.run(
    ["git", "clone", str(public), str(local)],
    check=True,
    capture_output=True,
    text=True,
  )
  git(local, "config", "user.name", "Test")
  git(local, "config", "user.email", "test@example.com")
  (local / "deleted.txt").unlink()
  (local / "kept.txt").write_text("local\n", encoding="utf-8")
  git(local, "add", "-A")
  git(local, "commit", "-m", "local change")
  local_sha = git(local, "rev-parse", "HEAD")
  local_tree = git(local, "rev-parse", "HEAD^{tree}")
  bundle = tmp_path / "local.bundle"
  git(local, "bundle", "create", str(bundle), "HEAD", f"^{base_sha}")

  baked = tmp_path / "baked"
  subprocess.run(
    ["git", "clone", "--depth", "1", f"file://{public}", str(baked)],
    check=True,
    capture_output=True,
    text=True,
  )
  git(baked, "fetch", "--depth", "1", str(public), base_sha)
  git(baked, "fetch", "--no-tags", str(bundle), "HEAD")
  assert git(baked, "rev-parse", "FETCH_HEAD") == local_sha
  git(baked, "checkout", "--detach", local_sha)

  assert not (baked / "deleted.txt").exists()
  assert (baked / "kept.txt").read_text(encoding="utf-8") == "local\n"
  assert git(baked, "rev-parse", "HEAD^{tree}") == local_tree


def test_node_runtime_satisfies_the_pinned_agent_browser_engine():
  dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
  preship = (ROOT / "scripts" / "preship-gate.sh").read_text(encoding="utf-8")
  assert "FROM node:24-trixie-slim AS node-runtime" in dockerfile
  pinned_script_packages = {
    "@openai/codex": "CODEX_VERSION",
    "agent-browser": "AGENT_BROWSER_VERSION",
  }
  for version_argument in pinned_script_packages.values():
    assert re.search(
      rf"^ARG {version_argument}=\d+\.\d+\.\d+$",
      dockerfile,
      re.MULTILINE,
    )
  apt_layer = dockerfile[
    dockerfile.index("# System deps and global npm packages"):
    dockerfile.index("# tectonic is a server-side subprocess")
  ]
  for package, version_argument in pinned_script_packages.items():
    assert apt_layer.count(f"{package}@${{{version_argument}}}") == 2
  assert "--engine-strict --strict-allow-scripts" in apt_layer
  for package in ("jq", "ripgrep", "sqlite3", "unzip"):
    assert re.search(rf"\b{package}\b", apt_layer)
  # The image-owned agent-browser config registers nothing a workspace could
  # extend: it names only a browser the image itself installed.
  config_layer = dockerfile[
    dockerfile.index("RUN install -d -m 0755 /app"):
    dockerfile.index("chmod 0644 /app/agent-browser-config.json")
  ]
  assert "printf '{\"executablePath\": \"/usr/bin/chromium\"}\\n';" in config_layer
  assert "fi > /app/agent-browser-config.json" in config_layer
  assert "node:24-trixie-slim sh -c" in preship
  assert "node:22" not in dockerfile
  assert "node:22" not in preship


def test_amd64_agents_default_to_the_headless_shell_matching_full_chrome():
  """A 1 GB container cannot start full Chrome; the lean shell must be default.

  Full Chrome stays installed for full-browser features. Both come from the
  same pinned Chrome for Testing version, and only full Chrome sits where
  agent-browser's own `chrome-*` discovery looks.
  """
  dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
  shell = "/browsers/headless-shell/chrome-headless-shell"
  browser_layer = dockerfile[
    dockerfile.index("ARG CHROME_VERSION="):
    dockerfile.index("# Only Liberation fonts are installed")
  ]
  assert 'mv /tmp/cft/chrome-linux64 "${browsers}/chrome-${CHROME_VERSION}"' in browser_layer
  assert 'mv /tmp/cft/chrome-headless-shell-linux64 "${browsers}/headless-shell"' in browser_layer
  assert f'"${{browsers}}/headless-shell/chrome-headless-shell" --version' in browser_layer
  assert "chown -R mobius:mobius /opt/agent-browser" in browser_layer

  config_layer = dockerfile[
    dockerfile.index("RUN install -d -m 0755 /app"):
    dockerfile.index("chmod 0644 /app/agent-browser-config.json")
  ]
  assert (
    f"printf '{{\"executablePath\": \"/opt/agent-browser{shell}\"}}\\n';"
  ) in config_layer
  assert "printf '{}\\n';" not in config_layer


def test_chrome_for_testing_downloads_are_pinned_and_sha256_verified():
  """Chrome for Testing publishes no checksums, so the image pins its own.

  An unpinned `agent-browser install` took whatever Stable was current at
  build time and trusted it on TLS alone (mobius-os/mobius#1849).
  """
  dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
  assert not re.search(r"^\s*agent-browser install\b", dockerfile, re.MULTILINE)
  assert re.search(r"^ARG CHROME_VERSION=\d+\.\d+\.\d+\.\d+$", dockerfile, re.MULTILINE)
  for argument in ("CHROME_SHA256", "CHROME_HEADLESS_SHELL_SHA256"):
    assert re.search(rf"^ARG {argument}=[0-9a-f]{{64}}$", dockerfile, re.MULTILINE)
  browser_layer = dockerfile[
    dockerfile.index("ARG CHROME_VERSION="):
    dockerfile.index("# Only Liberation fonts are installed")
  ]
  assert (
    'base="https://storage.googleapis.com/chrome-for-testing-public/'
    '${CHROME_VERSION}/linux64"'
  ) in browser_layer
  assert '"$CHROME_SHA256" /tmp/chrome.zip' in browser_layer
  assert '"$CHROME_HEADLESS_SHELL_SHA256" /tmp/headless-shell.zip' in browser_layer
  assert "| sha256sum -c -; \\" in browser_layer
  # Verification happens before either archive is unpacked.
  assert browser_layer.index("sha256sum -c -") < browser_layer.index("unzip")


def test_tectonic_release_is_verified_for_supported_image_architectures():
  dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
  tectonic_layer = dockerfile[
    dockerfile.index("ARG TECTONIC_VERSION="):
    dockerfile.index("# GitHub CLI:")
  ]

  for architecture in ("AMD64", "ARM64"):
    assert re.search(
      rf"^ARG TECTONIC_SHA256_{architecture}=[0-9a-f]{{64}}$",
      tectonic_layer,
      re.MULTILINE,
    )
  assert "amd64) target=x86_64" in tectonic_layer
  assert "arm64) target=aarch64" in tectonic_layer
  assert 'echo "${sha256}  /tmp/${tarball}" | sha256sum -c -' in tectonic_layer


def test_image_deduplicates_agent_cli_payloads_without_breaking_sdk_contracts():
  dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
  requirements = (ROOT / "backend" / "requirements.txt").read_text(
    encoding="utf-8"
  )
  requirements_lock = (ROOT / "backend" / "requirements.lock").read_text(
    encoding="utf-8"
  )

  requirements_layer = dockerfile[
    dockerfile.index("COPY backend/requirements.txt backend/requirements.lock ./"):
    dockerfile.index("# openai-codex Python SDK:")
  ]
  assert (
    "pip install --no-cache-dir --require-hashes -r requirements.lock"
    in requirements_layer
  )
  sdk_pin = re.search(r"(?m)^claude-agent-sdk==[^\s]+", requirements).group(0)
  assert sdk_pin in requirements_lock
  assert (
    'Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"'
    in requirements_layer
    and 'ln -s "$(python -c' in requirements_layer
    and 'Path(shutil.which("claude")).samefile' in requirements_layer
    and 'claude --version | grep -Fx "$(python -c' in requirements_layer
    and 'from claude_agent_sdk._cli_version import __cli_version__' in requirements_layer
    and 'print(__cli_version__ + " (Claude Code)")' in requirements_layer
  )
  assert "CLAUDE_CODE_VERSION" not in dockerfile
  install_layer = dockerfile[
    dockerfile.index("RUN apt-get update"):
    dockerfile.index("# Capture each installed agent CLI's publish date")
  ]
  assert "@anthropic-ai/claude-code" not in install_layer
  release_dates_layer = dockerfile[
    dockerfile.index("# Capture each installed agent CLI's publish date"):
    dockerfile.index("# Install the shell and mini-app compiler dependency tree")
  ]
  assert "cp.execSync('claude --version')" in release_dates_layer
  assert "'@anthropic-ai/claude-code':claude" in release_dates_layer

  codex_layer = dockerfile[
    dockerfile.index("# openai-codex Python SDK:"):
    dockerfile.index("# Capture each installed agent CLI's publish date")
  ]
  assert "pip install --no-cache-dir --no-deps" in codex_layer
  assert '"openai-codex==${CODEX_SDK_VERSION}"' in codex_layer
  assert '"openai-codex-cli-bin==${CODEX_SDK_VERSION}"' in codex_layer
  assert 'rm -rf "${_codex_cli_bin}/bin"' in codex_layer
  assert 'ln -s /usr/local/bin/codex "${_codex_cli_bin}/bin/codex"' in codex_layer
  assert "bundled_codex_path().samefile" in codex_layer
  assert "pip check" in codex_layer
  assert "matching cli-bin package is retained for SDK compatibility" in requirements


def test_production_image_keeps_persistent_sso_checkouts_bootable():
  dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
  fingerprint_paths = dependency_fingerprint_paths(ROOT)
  requirements = (ROOT / "backend" / "requirements.txt").read_text(
    encoding="utf-8"
  )
  requirements_lock = (ROOT / "backend" / "requirements.lock").read_text(
    encoding="utf-8"
  )
  shim_root = ROOT / "backend" / "legacy_runtime"
  probe_path = shim_root / "verify_jose.py"
  probe = probe_path.read_text(encoding="utf-8")
  subprocess.run(
    [sys.executable, "-B", str(probe_path)],
    check=True,
    capture_output=True,
    text=True,
    env={**os.environ, "PYTHONPATH": str(shim_root)},
  )

  for unsafe_dependency in ("python-jose", "ecdsa"):
    assert unsafe_dependency not in requirements.lower()
    assert unsafe_dependency not in requirements_lock.lower()
  assert (
    "COPY backend/legacy_runtime/jose/ "
    "/usr/local/lib/python3.12/site-packages/jose/"
  ) in dockerfile
  assert dockerfile.index("> /app/test-image-fingerprint") < dockerfile.index(
    "COPY backend/legacy_runtime/jose/ "
    "/usr/local/lib/python3.12/site-packages/jose/"
  )
  assert "from jose import JWTError, jwt" in probe
  assert "jwt.encode" in probe
  assert "jwt.decode" in probe
  assert "except JWTError:" in probe
  fingerprint_paths = dependency_fingerprint_paths(ROOT)
  assert "backend/legacy_runtime/jose/__init__.py" in fingerprint_paths
  assert "backend/legacy_runtime/verify_jose.py" in fingerprint_paths
  assert "COPY backend/legacy_runtime/verify_jose.py" in dockerfile
  assert (
    "COPY backend/legacy_runtime/ "
    "/tmp/test-image-inputs/backend/legacy_runtime/"
  ) in dockerfile
  assert "python /tmp/verify-legacy-jose.py" in dockerfile


def test_pre_push_syntax_check_keeps_bytecode_out_of_checkout():
  hook = (ROOT / "scripts" / "githooks" / "pre-push").read_text(
    encoding="utf-8"
  )
  assert 'PYTHONPYCACHEPREFIX="$PP_TMP/pycache"' in hook


def test_pre_push_only_runs_frontend_suite_with_complete_dependencies():
  hook = (ROOT / "scripts" / "githooks" / "pre-push").read_text(
    encoding="utf-8"
  )
  assert "npm ls --depth=0" in hook
  assert "dependency tree unavailable or incomplete" in hook


def test_identity_verifier_allows_the_mobius_owned_platform_repo():
  verifier = (ROOT / "backend/scripts/verify_test_runtime.py").read_text(
    encoding="utf-8"
  )
  assert 'f"safe.directory={PLATFORM_ROOT}"' in verifier


def test_pre_push_rejects_main_and_keeps_schema_history_local():
  hook = (ROOT / "scripts" / "githooks" / "pre-push").read_text(
    encoding="utf-8"
  )
  assert 'refs/heads/main)' in hook
  assert "direct updates to main are prohibited" in hook
  assert "scripts/submit-pr.sh" in hook
  assert '${MOBIUS_PREPUSH_FULL:-0}' in hook
  assert 'this push does not update main' in hook
  assert 'full suite currently ~10m' in hook
  assert "check-schema-migrations.py" in hook
  assert "schema-migration-history" in hook


def test_git_doctor_compares_installed_hooks_to_landed_main():
  doctor = (ROOT / "scripts" / "git-doctor.sh").read_text(encoding="utf-8")
  assert 'origin/main:$source_path' in doctor
  assert 'git show "origin/main:$source_path"' in doctor


def test_submit_pr_rechecks_landed_hooks_after_refresh():
  submit = (ROOT / "scripts" / "submit-pr.sh").read_text(encoding="utf-8")
  initial_doctor = submit.index("scripts/git-doctor.sh --fix")
  fetch = submit.index("git fetch origin main")
  rebase = submit.index("git rebase origin/main")
  publish = submit.index('info "publishing ${branch}"')
  refreshed_segment = submit[rebase:publish]

  # The first doctor repairs pre-existing shared-repo corruption. The second
  # enforces any hook policy that the fetch just landed.
  assert initial_doctor < fetch < rebase < publish
  assert "scripts/git-doctor.sh --fix" in refreshed_segment


def test_test_runtime_seed_precedes_selection_and_skips_reconcile():
  entrypoint = (
    ROOT / "backend" / "scripts" / "entrypoint.sh"
  ).read_text(encoding="utf-8")
  seed_call = '_platform_seed_test_checkout || exit 1'
  selection = 'if [ ! -d "$_platform_app" ]; then'
  assert entrypoint.index(seed_call) < entrypoint.index(selection)
  # The disposable test checkout is probed directly; no update is settled.
  test_branch = entrypoint.index('elif [ "${MOBIUS_TEST_RUNTIME:-0}" = "1" ]; then')
  branch = entrypoint[test_branch:entrypoint.index("\nelse\n", test_branch)]
  assert "_platform_import_probe" in branch
  assert "_platform_serve_checkout" not in branch


def test_test_runtime_seed_preserves_non_group_writable_source_modes():
  entrypoint = (
    ROOT / "backend" / "scripts" / "entrypoint.sh"
  ).read_text(encoding="utf-8")
  seed = entrypoint[
    entrypoint.index("_platform_seed_test_checkout() {"):
    entrypoint.index("_platform_use_direct() {")
  ]

  archive = seed[
    seed.index("git -c safe.directory="):
    seed.index("archive --format=tar")
  ]
  assert "-c tar.umask=0022" in archive


def test_platform_boot_has_one_main_reconcile_path():
  entrypoint = (
    ROOT / "backend" / "scripts" / "entrypoint.sh"
  ).read_text(encoding="utf-8")

  assert "MOBIUS_PLATFORM_RELEASE_REF" not in entrypoint
  assert "managed_release" not in entrypoint
  # One boot path: the image's own transaction, then its fail-closed guard.
  activate = "if ! _platform_boot activate 2>&1; then"
  assert entrypoint.count(activate) == 1
  assert entrypoint.index(activate) < entrypoint.index(
    "if ! _platform_boot guard 2>&1; then"
  )
  assert "reconcile_clone_sync" not in entrypoint
  # A fresh seed and an existing checkout take the same transaction.
  selection = entrypoint[entrypoint.index('if [ ! -d "$_platform_app" ]; then'):]
  bootstrap = selection[:selection.index("elif ! _platform_git_valid; then")]
  assert "_platform_bootstrap && _platform_git_valid; then\n    _platform_serve_checkout" in bootstrap
  assert selection.count("_platform_serve_checkout") == 2


def test_browser_setup_fails_closed_before_auth_and_never_wipes_chats():
  setup = (ROOT / "tests" / "auth.setup.mjs").read_text(encoding="utf-8")
  marker_probe = 'request.get(`${BASE}/api/version`'
  auth_write = 'request.post(`${BASE}/api/auth/setup`'
  assert marker_probe in setup
  assert "version?.test_runtime !== true" in setup
  assert setup.index(marker_probe) < setup.index(auth_write)
  assert 'request.get(`${BASE}/api/chats`' not in setup
  assert 'request.delete(`${BASE}/api/chats/' not in setup


def test_chat_cleanup_uses_registered_ids_without_account_listing():
  tracker = (ROOT / "tests" / "_chatTracker.mjs").read_text(encoding="utf-8")
  assert "registerCreatedChats" in tracker
  assert "drainCreatedChats" in tracker
  assert "Promise.all(ids.map" in tracker
  assert 'request.get(`${BASE}/api/chats`' not in tracker


def test_local_browser_e2e_is_explicit_and_disposable():
  config = (ROOT / "playwright.config.mjs").read_text(encoding="utf-8")
  runner = (ROOT / "scripts" / "playwright-local.sh").read_text(encoding="utf-8")
  assert "MOBIUS_LOCAL_E2E" in config
  assert "MOBIUS_AUTH_FILE" in config
  assert "--allow-local-e2e" in runner
  assert "down -v --remove-orphans" in runner
  assert 'value.get("test_runtime") is not True' in runner
  assert 'MOBIUS_AUTH_FILE="$auth_file"' in runner
  assert 'git clone --quiet --no-local "$ROOT" "$snapshot_dir"' in runner
  assert '--project-directory "$snapshot_dir"' in runner
  assert 'cd "$snapshot_dir"' in runner
  assert 'MOBIUS_LOCAL_E2E_WORKERS:-1' in runner
  assert 'MOBIUS_LOCAL_E2E_WORKERS must be a positive integer' in runner
  assert '"$snapshot_dir/node_modules/.bin/playwright" test "$@" --workers="$e2e_workers"' in runner
  assert "Local E2E artifacts retained at:" in runner
  assert 'compose logs --no-color app caddy fake-tandoor' in runner
  assert 'MOBIUS_LOCAL_E2E_KEEP_CACHE' in runner
  assert 'MOBIUS_LOCAL_E2E_KEEP_CACHE:-0' in runner
  assert 'mobius-local-e2e-cache-${checkout_id}:test' in runner
  assert 'MOBIUS_LOCAL_E2E_MIN_FREE_GB' in runner
  assert 'MOBIUS_LOCAL_E2E_MIN_FREE_GB:-20' in runner
  assert 'MOBIUS_LOCAL_E2E_ADMISSION_WAIT:-1800' in runner
  assert 'mobius-local-e2e-admission-${UID}.lock' in runner
  assert 'flock -w "$admission_wait" 8' in runner
  assert "docker system df" in runner
  assert 'docker image tag "$image_name" "$cache_image"' in runner
  assert 'docker image rm "$image_name"' in runner
  assert 'error: timed out waiting for the isolated test backend' in runner
  assert 'error: isolated test stack failed to start' in runner
  assert 'error: timed out waiting for isolated browser proxy' in runner


def _git_env(home: Path) -> dict[str, str]:
  """Minimal Git environment for nested-repository harnesses.

  These tests run near the end of the full suite and must not inherit any
  repository-discovery or temporary config variables exercised by earlier Git
  tests. A fresh HOME also prevents host/image user config from changing init
  or clone behavior.
  """
  home.mkdir(parents=True, exist_ok=True)
  empty_config = home / ".gitconfig-empty"
  empty_config.write_text("", encoding="utf-8")
  return {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": str(home),
    "XDG_CONFIG_HOME": str(home / ".config"),
    "TMPDIR": str(home),
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": str(empty_config),
  }


def _git(repo: Path, *args: str):
  result = subprocess.run(
    ["git", "-C", str(repo), *args], check=False, capture_output=True,
    text=True, env=_git_env(repo.parent),
  )
  if result.returncode != 0:
    raise AssertionError(
      f"git {' '.join(args)} failed ({result.returncode}): {result.stderr}"
    )
  return result


def _init_repo(repo: Path):
  repo.mkdir(parents=True)
  _git(repo, "init", "-q")
  _git(repo, "config", "user.name", "Test")
  _git(repo, "config", "user.email", "test@example.com")


def test_local_runner_refuses_uncommitted_edits_before_docker(tmp_path):
  repo = tmp_path / "repo"
  _init_repo(repo)
  (repo / "scripts").mkdir()
  shutil.copy2(ROOT / "scripts" / "playwright-local.sh", repo / "scripts")
  playwright = repo / "node_modules" / ".bin" / "playwright"
  playwright.parent.mkdir(parents=True)
  playwright.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
  playwright.chmod(0o755)
  tracked = repo / "tracked.txt"
  tracked.write_text("clean\n", encoding="utf-8")
  _git(repo, "add", ".")
  _git(repo, "commit", "-qm", "fixture")
  tracked.write_text("dirty\n", encoding="utf-8")

  fake_bin = tmp_path / "bin"
  fake_bin.mkdir()
  docker = fake_bin / "docker"
  docker.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
  docker.chmod(0o755)
  result = subprocess.run(
    [str(repo / "scripts" / "playwright-local.sh"), "--allow-local-e2e"],
    cwd=repo,
    capture_output=True,
    text=True,
    env={
      **_git_env(tmp_path),
      "PATH": f"{fake_bin}:{os.environ['PATH']}",
    },
  )
  assert result.returncode == 2
  assert "requires a committed revision" in result.stderr

  _git(repo, "restore", "tracked.txt")
  (repo / "new-source.py").write_text("untracked\n", encoding="utf-8")
  result = subprocess.run(
    [str(repo / "scripts" / "playwright-local.sh"), "--allow-local-e2e"],
    cwd=repo,
    capture_output=True,
    text=True,
    env={
      **_git_env(tmp_path),
      "PATH": f"{fake_bin}:{os.environ['PATH']}",
    },
  )
  assert result.returncode == 2
  assert "requires a committed revision" in result.stderr


def test_local_runner_serializes_worktrees_before_docker_probe(tmp_path):
  repo = tmp_path / "repo"
  _init_repo(repo)
  (repo / "scripts").mkdir()
  shutil.copy2(ROOT / "scripts" / "playwright-local.sh", repo / "scripts")
  playwright = repo / "node_modules" / ".bin" / "playwright"
  playwright.parent.mkdir(parents=True)
  playwright.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
  playwright.chmod(0o755)
  _git(repo, "add", ".")
  _git(repo, "commit", "-qm", "fixture")

  fake_bin = tmp_path / "bin"
  fake_bin.mkdir()
  docker_marker = tmp_path / "docker-called"
  docker = fake_bin / "docker"
  docker.write_text(
    f"#!/bin/sh\ntouch {docker_marker}\nexit 99\n",
    encoding="utf-8",
  )
  docker.chmod(0o755)
  runtime_dir = tmp_path / "runtime"
  runtime_dir.mkdir()
  lock_path = runtime_dir / f"mobius-local-e2e-admission-{os.getuid()}.lock"

  with lock_path.open("w", encoding="utf-8") as lock_file:
    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    result = subprocess.run(
      [str(repo / "scripts" / "playwright-local.sh"), "--allow-local-e2e"],
      cwd=repo,
      capture_output=True,
      text=True,
      env={
        **_git_env(tmp_path),
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "XDG_RUNTIME_DIR": str(runtime_dir),
        "MOBIUS_LOCAL_E2E_ADMISSION_WAIT": "0",
      },
    )

  assert result.returncode == 2
  assert "timed out after 0s waiting for the local E2E build slot" in result.stderr
  assert not docker_marker.exists()


def test_no_local_clone_from_linked_worktree_has_standalone_git_dir(tmp_path):
  repo = tmp_path / "repo"
  _init_repo(repo)
  (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
  _git(repo, "add", ".")
  _git(repo, "commit", "-qm", "fixture")
  linked = tmp_path / "linked"
  snapshot = tmp_path / "snapshot"
  _git(repo, "worktree", "add", "-q", "--detach", str(linked), "HEAD")

  subprocess.run(
    ["git", "clone", "--quiet", "--no-local", str(linked), str(snapshot)],
    check=True, env=_git_env(tmp_path),
  )
  assert (linked / ".git").is_file()
  assert (snapshot / ".git").is_dir()
  assert _git(snapshot, "rev-parse", "HEAD").stdout == _git(
    linked, "rev-parse", "HEAD"
  ).stdout


def test_documented_browser_commands_use_disposable_runner():
  contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
  test_script = (ROOT / "scripts" / "test.sh").read_text(encoding="utf-8")
  spec_text = "\n".join(
    path.read_text(encoding="utf-8") for path in (ROOT / "tests").glob("*.mjs")
  )
  assert "npx playwright test" not in contributing
  assert "npx playwright test" not in test_script
  assert "npx playwright test" not in spec_text
  assert "playwright-local.sh --allow-local-e2e" in contributing
  assert "playwright-local.sh --allow-local-e2e" in test_script
  assert '/home/' not in test_script


def _assert_pinned_action(workflow: str, action: str):
  uses = re.findall(
    rf"^\s*(?:-\s*)?uses:\s+{re.escape(action)}@(\S+)([^\n]*)$",
    workflow, re.MULTILINE,
  )
  assert uses, f"Required action missing: {action}"
  for ref, comment in uses:
    assert re.fullmatch(r"[0-9a-fA-F]{40}", ref), f"{action} needs a full commit SHA"
    assert re.fullmatch(r"\s+#\s+v\d+(?:\.\d+){0,2}\s*", comment), (
      f"{action} needs a version comment"
    )


@pytest.mark.parametrize("ref, comment", [
  ("v7", " # v7"),
  ("a" * 39, " # v7"),
  ("a" * 41, " # v7"),
  ("g" * 40, " # v7"),
  ("a" * 40, ""),
  ("a" * 40, " # pinned"),
])
def test_action_pin_contract_rejects_mutable_or_undocumented_refs(ref, comment):
  with pytest.raises(AssertionError):
    _assert_pinned_action(f"  - uses: actions/checkout@{ref}{comment}\n", "actions/checkout")


def test_action_pin_contract_checks_every_use_and_requires_the_step():
  with pytest.raises(AssertionError, match="Required action missing"):
    _assert_pinned_action("steps: []", "actions/checkout")
  with pytest.raises(AssertionError, match="full commit SHA"):
    _assert_pinned_action(
      f"- uses: actions/checkout@{'a' * 40} # v7\n- uses: actions/checkout@v7\n",
      "actions/checkout",
    )


@pytest.mark.parametrize("action", [
  "actions/checkout", "docker/setup-buildx-action", "docker/login-action",
  "docker/build-push-action",
])
def test_workflow_contract_accepts_action_pin_bumps(monkeypatch, action):
  workflow_path = ROOT / ".github" / "workflows" / "main-image.yml"
  original_read = Path.read_text
  workflow = workflow_path.read_text(encoding="utf-8")
  bumped, replacements = re.subn(
    rf"({re.escape(action)}@)[0-9a-f]{{40}}", rf"\g<1>{'b' * 40}", workflow,
  )
  assert replacements > 0

  def read_text(path, *args, **kwargs):
    return bumped if path == workflow_path else original_read(path, *args, **kwargs)

  monkeypatch.setattr(Path, "read_text", read_text)
  test_manual_and_pull_request_runs_cover_suites_and_main_image()


def test_manual_and_pull_request_runs_cover_suites_and_main_image():
  test_workflow = (ROOT / ".github" / "workflows" / "test.yml").read_text(
    encoding="utf-8"
  )
  image_workflow = (
    ROOT / ".github" / "workflows" / "main-image.yml"
  ).read_text(encoding="utf-8")
  dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
  assert not (
    ROOT / ".github" / "workflows" / "external-recovery-image.yml"
  ).exists()
  assert not (
    ROOT / ".github" / "workflows" / "core-digest-image.yml"
  ).exists()
  test_triggers = test_workflow.split("\npermissions:\n", 1)[0]
  image_triggers = image_workflow.split("\npermissions:\n", 1)[0]
  # The backend check spans its checks, test shards and the combining gate.
  backend = test_workflow.split("\n  backend-checks:\n", 1)[1].split(
    "\n  frontend-unit:\n", 1,
  )[0]
  e2e = test_workflow.split("\n  e2e-tests:\n", 1)[1]

  assert "pull_request:\n" in test_triggers
  assert "workflow_dispatch:\n" in test_triggers
  assert "push:\n" not in test_triggers
  backend_env = (
    ROOT / ".github" / "actions" / "backend-env" / "action.yml"
  ).read_text(encoding="utf-8")
  assert backend.count("uses: ./.github/actions/backend-env") == 2
  assert "needs: [backend-checks, backend-tests]" in backend
  assert "openai-codex==$(sed -n 's/^ARG CODEX_SDK_VERSION=//p' Dockerfile)" in backend_env
  for job in (backend, e2e):
    assert "github.event_name == 'pull_request'" not in job
    assert "refs/heads/integration/" not in job
  assert "github.event_name != 'pull_request'" not in backend
  assert "if: github.event_name != 'pull_request'" in e2e
  # e2e is split 3-way to reduce elapsed browser-suite time for merge-group
  # and manually dispatched runs without crowding the shared runner pool.
  assert "fail-fast: false" in e2e
  assert "shard: [1, 2, 3]" in e2e
  # The production boot transaction runs once per run in its own job, in
  # parallel with the shards, never on a shard.
  e2e_boot = test_workflow.split("\n  e2e-boot:\n", 1)[1].split("\n  e2e:\n", 1)[0]
  assert "if: github.event_name != 'pull_request'" in e2e_boot
  assert "needs: privacy" in e2e_boot
  assert "BUILD_SHA=${{ github.sha }}" in e2e_boot
  assert "run: scripts/test-boot-transaction.sh mobius-test:ci" in e2e_boot
  assert "test-boot-transaction.sh" not in e2e
  # The shard denominator is derived from strategy.job-total rather than a
  # second hardcoded count, so resizing the matrix can't silently drop
  # coverage by leaving a duplicate total out of sync with it.
  assert "--shard=${{ matrix.shard }}/${{ strategy.job-total }}" in e2e
  assert "needs: privacy" in e2e
  assert "needs: backend" not in e2e
  assert "cache-from: type=gha" in e2e
  assert "cache-to:" not in e2e

  assert "push:\n" in image_triggers
  assert "    branches: [main, stable]\n" in image_triggers
  assert "workflow_dispatch:\n" in image_triggers
  assert "packages: write" in image_workflow
  assert "push: true" in image_workflow
  assert "BUILD_SHA=${{ github.sha }}" in image_workflow
  assert "MOBIUS_IMAGE_REPOSITORY }}:sha-${{ github.sha }}" in image_workflow
  assert "MOBIUS_IMAGE_REPOSITORY }}:main" in image_workflow
  assert "mobius-main-image-promotion" in image_workflow
  assert "gh api \"repos/$GITHUB_REPOSITORY/commits/main\"" in image_workflow
  assert (
    "docker buildx imagetools create --prefer-index=false"
    in image_workflow
  )
  assert '--tag "$MAIN_IMAGE" "$SHA_IMAGE"' in image_workflow
  assert image_workflow.count("--format '{{json .Manifest}}'") == 3
  assert "--format '{{json .Image.Config.Labels}}'" in image_workflow
  assert '."org.opencontainers.image.revision"' in image_workflow
  assert '."org.opencontainers.image.source"' in image_workflow
  assert 'org.opencontainers.image.revision="${BUILD_SHA}"' in dockerfile
  assert (
    'org.opencontainers.image.source="https://github.com/mobius-os/mobius"'
    in dockerfile
  )
  assert image_workflow.count("for _ in $(seq 1 12)") == 2
  assert "recovery" not in image_workflow.lower()
  assert "core-releases" not in image_workflow
  for action in (
    "actions/checkout", "docker/setup-buildx-action", "docker/login-action",
    "docker/build-push-action",
  ):
    _assert_pinned_action(image_workflow, action)
  assert "DOCKER_BUILD_RECORD_UPLOAD: 'false'" in image_workflow


def test_stable_release_offers_only_a_proven_commit_of_stable():
  workflows = ROOT / ".github" / "workflows"
  release = (workflows / "stable-release.yml").read_text(encoding="utf-8")
  image_workflow = (workflows / "main-image.yml").read_text(encoding="utf-8")
  triggers = release.split("\npermissions:\n", 1)[0]

  assert "    tags: ['v*']\n" in triggers
  assert "workflow_dispatch" not in triggers
  assert "branches:" not in triggers
  # The release moves tags of an image the protected branch already
  # published. A second publisher would be a second root-code authority.
  assert "docker/build-push-action" not in release
  # Every waiting tag keeps its place: the default queue drops all but one.
  assert "group: mobius-stable-release" in release
  assert "cancel-in-progress: false" in release
  assert "queue: max" in release
  # The draft is recorded before any image tag moves, and published last.
  steps = [
    release.index(f"stable-release.py {step}")
    for step in ("gate", "proof", "record", "publish")
  ]
  move = release.index(
    '--tag "$VERSION_IMAGE" --tag "$STABLE_IMAGE" "ghcr.io/mobius-os/mobius@$DIGEST"'
  )
  assert steps == sorted(steps)
  assert steps[2] < move < steps[3]
  # Only a new release chooses a build. Every release, resumed or new, moves
  # the image tags to the digest its draft names.
  proof = release.split("      - id: proof\n", 1)[1].split("      - id: record\n", 1)[0]
  assert "if: steps.gate.outputs.state == 'new'" in proof
  assert release.count("steps.proof.outputs.digest") == 1
  moving = release.split("      - name: Move the stable and version image tags", 1)[1]
  assert "DIGEST: ${{ steps.record.outputs.digest }}" in moving.split("        run:", 1)[0]
  for action in (
    "actions/checkout", "docker/setup-buildx-action", "docker/login-action",
  ):
    _assert_pinned_action(release, action)

  # Creating stable from a commit of main must not rebuild that commit's
  # image, and a merge into stable must not move the main tag.
  assert "github.event.created != true" in image_workflow
  promote = image_workflow.split("\n  promote-main:\n", 1)[1]
  assert "github.ref == 'refs/heads/main'" in promote.split("\n    needs:", 1)[0]
  # A stable commit is published only when the merge queue tested it as merged.
  # The decision is stable-release.py's, per required check: the run's own
  # conclusion also counts jobs that never hold a merge back.
  publish = image_workflow.split("\n  publish:\n", 1)[1].split("\n  host-helper-adoption:\n", 1)[0]
  tested = publish.split("      - name: Require that stable received a tested merge\n", 1)[1]
  tested = tested.split("\n      - ", 1)[0]
  assert "if: github.ref == 'refs/heads/stable'" in tested
  assert "run: python3 scripts/stable-release.py tested" in tested
  assert "status=success" not in publish
  gate = publish.index("stable-release.py tested")
  assert publish.index("actions/checkout") < gate < publish.index("docker/build-push-action")
  # The proof names the digest that passed, after the launcher proof.
  prove = image_workflow.split("\n  prove:\n", 1)[1].split("\n  promote-main:\n", 1)[0]
  assert "needs: [publish, host-helper-adoption]" in prove
  assert "name: image-proof" in prove
  _assert_pinned_action(prove, "actions/upload-artifact")
  # On stable the launcher proof starts from the published release owners run
  # and binds both images by digest; the proof records what it verified.
  launcher = image_workflow.split("\n  host-helper-adoption:\n", 1)[1].split("\n  prove:\n", 1)[0]
  seed = launcher.split("      - id: seed\n", 1)[1].split("      - id: launcher\n", 1)[0]
  assert "if: github.ref == 'refs/heads/stable'" in seed
  assert "run: python3 scripts/stable-release.py seed" in seed
  assert 'previous="$SEED_COMMIT"' in launcher
  bound = (
    'sudo env MOBIUS_PREVIOUS_DIGEST="$SEED_DIGEST" MOBIUS_TARGET_DIGEST="$EXPECTED_DIGEST" \\\n'
    '            scripts/test-host-helper.sh "$previous" "$GITHUB_SHA"\n'
    '          echo "digest=$EXPECTED_DIGEST" >> "$GITHUB_OUTPUT"\n'
  )
  assert launcher.rstrip("\n").endswith(bound.rstrip("\n"))
  # main keeps its launcher proof and its promotion exactly as they were.
  unbound = (
    '          if [ "$GITHUB_REF" != refs/heads/stable ]; then\n'
    '            sudo scripts/test-host-helper.sh "$previous" "$GITHUB_SHA"\n'
    '            exit 0\n'
    '          fi\n'
  )
  assert unbound in launcher and launcher.index(unbound) < launcher.index(bound)
  assert "digest: ${{ steps.launcher.outputs.digest }}" in launcher
  assert "seed: ${{ steps.seed.outputs.seed }}" in launcher
  assert '[ "$GITHUB_REF" = refs/heads/stable ] && [ "$LAUNCHER_DIGEST" != "$EXPECTED_DIGEST" ]' in prove
  assert "'{commit: $commit, digest: $digest, seed: $seed}' > image-proof.json" in prove
  assert "LAUNCHER_DIGEST" not in promote and "SEED" not in promote


@pytest.mark.parametrize("event, boot, tests, shards, passes", [
  ("merge_group", "success", "success", ["success"] * 3, True),
  # GitHub can call the matrix a success when a shard never got a runner.
  ("merge_group", "success", "success", ["success", "cancelled", "success"], False),
  ("merge_group", "success", "success", ["success"] * 2, False),
  ("merge_group", "success", "success", [], False),
  ("merge_group", "success", "failure", ["success", "failure", "success"], False),
  ("merge_group", "failure", "success", ["success"] * 3, False),
  ("merge_group", "skipped", "skipped", ["skipped"], False),
  ("workflow_dispatch", "skipped", "skipped", ["skipped"], False),
  ("pull_request", "skipped", "skipped", ["skipped"], True),
])
def test_the_required_browser_check_passes_only_when_every_browser_job_did(
  tmp_path, event, boot, tests, shards, passes,
):
  # Pull requests skip the browser jobs; nowhere else may a skip pass.
  jobs = yaml.safe_load(
    (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
  )["jobs"]
  job, step = jobs["e2e"], jobs["e2e"]["steps"][0]
  assert job["if"] == "always()" and set(job["needs"]) == {"e2e-boot", "e2e-tests"}
  assert int(step["env"]["SHARDS"]) == len(jobs["e2e-tests"]["strategy"]["matrix"]["shard"])
  gh = tmp_path / "gh"
  gh.write_text("#!/bin/sh\nprintf '%s\\n' " + " ".join(shards) + "\n" if shards else "#!/bin/sh\n")
  gh.chmod(0o755)
  result = subprocess.run(
    ["bash", "-e", "-c", step["run"]], capture_output=True,
    env={
      "PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_EVENT_NAME": event,
      "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "1", "BOOT": boot, "TESTS": tests,
      "SHARDS": step["env"]["SHARDS"],
    },
  )
  assert (result.returncode == 0) is passes


def test_hosted_concurrency_is_scoped_to_the_pull_request():
  workflow = (ROOT / ".github" / "workflows" / "test.yml").read_text(
    encoding="utf-8"
  )
  assert (
    "group: tests-pr-${{ github.event.pull_request.number || github.ref }}"
    in workflow
  )
  # A required-check merge queue needs the suite to run on merge_group too,
  # where pull_request.number is null (hence the github.ref fallback above).
  assert "merge_group:" in workflow
  assert "github.event.pull_request.head.ref" not in workflow
  assert "cancel-in-progress: true" in workflow


def test_installed_codex_sdk_matches_the_release_pin():
  """A stale shared venv must not run SDK-shape tests against another pin.

  Hosted CI installs exactly this pin (.github/actions/backend-env). A local
  venv built from requirements.lock alone has no SDK and nothing to compare.
  """
  import importlib.metadata

  import pytest

  try:
    installed = importlib.metadata.version("openai-codex")
  except importlib.metadata.PackageNotFoundError:
    pytest.skip("openai-codex is not installed in this runtime")
  dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
  match = re.search(r"(?m)^ARG CODEX_SDK_VERSION=(\S+)$", dockerfile)
  assert match, "Dockerfile must pin CODEX_SDK_VERSION"
  assert installed == match.group(1)
