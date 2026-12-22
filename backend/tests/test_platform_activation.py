"""Activation classification is one ordered contract across deployments."""

import ast
import re
from pathlib import Path

import pytest

from app import platform_activation as activation


@pytest.fixture(autouse=True)
def _agent_sudo_on_by_default(monkeypatch):
  """The suite's default is the unset kill switch; sudo-off tests opt in."""
  monkeypatch.delenv("MOBIUS_AGENT_SUDO", raising=False)


_BAKED_BOOT_INPUTS = (
  "backend/app/__init__.py",
  "backend/app/memory_observability.py",
  "backend/app/platform_boot.py",
  "backend/app/platform_update.py",
  "backend/app/platform_channel.py",
  "backend/app/local_change_tests.py",
  "backend/app/removed_references.py",
  "backend/app/platform_activation.py",
  "backend/app/app_git.py",
  "backend/app/runtime_provenance.py",
  "backend/app/managed_paths.py",
  "backend/app/config.py",
  "backend/app/restart_util.py",
)


@pytest.mark.parametrize("deployment", ["self_hosted", "railway"])
@pytest.mark.parametrize("path", _BAKED_BOOT_INPUTS)
def test_baked_platform_boot_inputs_cannot_be_activated_by_server_restart(path, deployment):
  impact = activation.classify_activation([path], deployment=deployment)
  assert impact["required_actions"] == ["image_rebuild"]
  assert activation.path_is_image_owned(path)
  assert activation.backend_import_probe_required([path])


def test_proved_served_boot_debt_is_an_independent_action():
  path = "backend/app/config.py"
  impact = activation.classify_activation(
    ["Dockerfile"], served_restart_paths=[path],
  )
  assert impact["required_actions"] == ["server_restart", "image_rebuild"]
  assert any(reason["code"] == "served_boot_module" and reason["paths"] == [path]
             for reason in impact["reasons"])


def test_baked_boot_inventory_covers_package_initialization_and_static_imports():
  root = Path(__file__).resolve().parents[2]
  pending = {"__init__", "platform_boot", "platform_update"}
  visited = set()
  while pending:
    name = pending.pop()
    visited.add(name)
    module = ast.parse((root / f"backend/app/{name}.py").read_text())
    for node in module.body:
      if isinstance(node, ast.ImportFrom):
        if node.module == "app":
          imported = {alias.name for alias in node.names}
        elif node.module and node.module.startswith("app."):
          imported = {node.module.split(".")[1]}
        else:
          continue
        pending.update(imported - visited)
  assert {f"backend/app/{name}.py" for name in visited} == set(_BAKED_BOOT_INPUTS)
  assert set(activation.IMAGE_PLATFORM_BOOT_MODULES) == set(_BAKED_BOOT_INPUTS)
  entrypoint = (root / "backend/scripts/entrypoint.sh").read_text()
  assert "cd /app/platform-baked/backend" in entrypoint
  assert "python3 -m app.platform_boot" in entrypoint


def test_baked_boot_inputs_share_image_hashes_without_becoming_package_fingerprints(tmp_path):
  for path in (*_BAKED_BOOT_INPUTS, "backend/app/main.py", "backend/app/routes/chats.py"):
    source = tmp_path / path
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("VALUE = 1\n")
  assert set(activation.image_input_paths(tmp_path)) == set(_BAKED_BOOT_INPUTS)
  assert set(activation.image_input_hashes(tmp_path)) == set(_BAKED_BOOT_INPUTS)
  assert not set(_BAKED_BOOT_INPUTS) & set(activation.dependency_fingerprint_paths(tmp_path))
  for path in ("backend/app/main.py", "backend/app/routes/chats.py", "backend/app/new_server.py"):
    assert activation.classify_activation([path])["required_actions"] == ["server_restart"]
    assert activation.backend_import_probe_required([path])
  assert set(activation.classify_activation([
    "backend/app/platform_boot.py", "backend/app/main.py", "Caddyfile",
  ], deployment="self_hosted")["required_actions"]) == {
    "image_rebuild", "server_restart", "proxy_reload",
  }


def test_ordered_levels_choose_the_highest_effective_action():
  impact = activation.classify_activation(
    ["frontend/src/App.jsx", "backend/app/main.py", "Dockerfile"],
    deployment="self_hosted",
  )

  assert impact["level"] == "image_rebuild"
  assert {reason["code"] for reason in impact["reasons"]} == {
    "live_source", "server_runtime", "container_image_definition",
  }


def test_deployment_specific_inputs_share_contract_without_fake_commands():
  caddy_on_railway = activation.classify_activation(
    ["Caddyfile"], deployment="railway",
  )
  railway_on_self_hosted = activation.classify_activation(
    ["railway.toml"], deployment="self_hosted",
  )

  assert caddy_on_railway["level"] == "live"
  assert caddy_on_railway["reasons"] == []
  assert railway_on_self_hosted["level"] == "live"
  assert railway_on_self_hosted["reasons"] == []


def test_required_railway_migration_guidance_does_not_promise_an_image_rebuild():
  impact = activation.classify_activation(
    ["deployment/railway-topology.required"], deployment="railway",
  )

  assert impact["level"] == "container_recreate"
  guidance = " ".join(impact["guidance"])
  assert "finish this change in Railway" in guidance
  assert "Möbius will rebuild Railway" not in guidance


def test_dependency_and_baked_runtime_never_degrade_to_restart_only():
  # Python deps and baked-runtime inputs require a reviewed image. Frontend
  # deps remain safe to install in the served frontend workspace.
  expected = {
    "backend/requirements.txt": "image_rebuild",
    "backend/requirements.lock": "image_rebuild",
    "backend/scripts/entrypoint.sh": "image_rebuild",
    "backend/runtime": "image_rebuild",
    "backend/runtime/restart_ledger.py": "image_rebuild",
    "protected-files.txt": "image_rebuild",
  }
  for path, level in expected.items():
    impact = activation.classify_activation([path], deployment="self_hosted")
    assert impact["level"] == level, path
    assert impact["level"] not in {"live", "server_restart"}, path


def test_skill_templates_follow_the_served_source_after_a_restart():
  # The server applies its own checkout's templates at startup, so a release
  # that only changes skill wording needs no new container image.
  for path in (
    "backend/scripts/init_skills.py",
    "backend/scripts/seed-skills/platform-maintenance.md",
  ):
    impact = activation.classify_activation([path], deployment="self_hosted")
    assert impact["level"] == "server_restart", path
    assert not activation.path_is_image_owned(path), path


def test_served_runtime_module_restarts_instead_of_rebuilding_the_image():
  # The frozen launcher starts the broker from the served checkout, so a local
  # edit there is an ordinary restart. Every other runtime module keeps the
  # image boundary, including one newly added there.
  assert activation.classify_activation(
    ["backend/runtime/identity_broker.py"], deployment="self_hosted",
  )["level"] == "server_restart"
  for path in (
    "backend/runtime/restart_ledger.py",
    "backend/runtime/served_runtime_launcher.py",
    "backend/runtime/anything_new.py",
  ):
    assert activation.classify_activation(
      [path], deployment="self_hosted",
    )["level"] == "image_rebuild", path


_BROKER = "backend/runtime/identity_broker.py"


@pytest.fixture
def agent_sudo_off(monkeypatch):
  monkeypatch.setenv("MOBIUS_AGENT_SUDO", "0")


def test_served_runtime_module_needs_an_image_when_agent_root_is_off(agent_sudo_off):
  # The launcher then runs the image broker: a same-epoch edit is ignored on
  # restart and a newer-epoch edit makes boot fall back to the baked platform,
  # so no edit to this path is ever loaded by a restart.
  impact = activation.classify_activation([_BROKER], deployment="self_hosted")

  assert impact["level"] == "image_rebuild"
  assert [reason["code"] for reason in impact["reasons"]] == ["image_run_runtime_module"]
  # Ownership for the damage check does not follow the switch: the build record
  # never carried the broker, so a local edit is not image damage.
  assert activation.runtime_module_is_image_owned("identity_broker.py") is False
  assert activation.runtime_module_is_image_owned("restart_ledger.py") is True
  assert activation.runs_from_image_when_agent_root_is_off(_BROKER) is True


def test_served_runtime_module_still_restarts_when_agent_root_is_on(monkeypatch):
  for value in (None, "1"):
    monkeypatch.delenv("MOBIUS_AGENT_SUDO", raising=False)
    if value is not None:
      monkeypatch.setenv("MOBIUS_AGENT_SUDO", value)
    impact = activation.classify_activation([_BROKER], deployment="self_hosted")
    assert impact["level"] == "server_restart", value
    assert activation.runtime_module_is_image_owned("identity_broker.py") is False
    assert activation.runs_from_image_when_agent_root_is_off(_BROKER) is False


def test_agent_root_switch_does_not_change_the_image_input_record(
  tmp_path, monkeypatch,
):
  """The image's recorded input hashes are built without the switch, so the
  path set must not depend on it or a sudo-off host would report permanent
  drift for an unedited broker."""
  runtime = tmp_path / "backend" / "runtime"
  runtime.mkdir(parents=True)
  (runtime / "identity_broker.py").write_text("BROKER_ROUTE_EPOCH = 1\n")
  (runtime / "restart_ledger.py").write_text("x = 1\n")
  monkeypatch.delenv("MOBIUS_AGENT_SUDO", raising=False)
  on = activation.image_input_paths(tmp_path)
  monkeypatch.setenv("MOBIUS_AGENT_SUDO", "0")

  assert activation.image_input_paths(tmp_path) == on
  assert activation.path_is_image_owned(_BROKER) is False


@pytest.fixture
def image_scripts(tmp_path, monkeypatch):
  """A stand-in for the image's scripts directory the helper loop links from."""
  directory = tmp_path / "image-scripts"
  directory.mkdir()
  monkeypatch.setattr(activation, "IMAGE_SCRIPTS_DIR", directory)
  return directory


def _executable(directory, name, mode=0o755):
  path = directory / name
  path.write_text("#!/bin/sh\n")
  path.chmod(mode)


def test_linked_helper_needs_an_image_when_agent_root_is_off(
  agent_sudo_off, image_scripts,
):
  _executable(image_scripts, "mapi")
  _executable(image_scripts, "pm-commit")
  _executable(image_scripts, "chat_wait.py", 0o644)

  impact = activation.classify_activation(
    ["backend/scripts/mapi"], deployment="self_hosted",
  )

  assert impact["level"] == "image_rebuild"
  assert [reason["code"] for reason in impact["reasons"]] == ["image_linked_helper"]
  # Not linked by the loop, or covered by an earlier rule: unchanged.
  for path, level in (
    ("backend/scripts/chat_wait.py", "live"),
    ("backend/scripts/not_in_the_image.py", "live"),
    ("backend/scripts/pm-commit", "server_restart"),
    ("backend/scripts/entrypoint.sh", "image_rebuild"),
    ("backend/scripts/sub/mapi", "live"),
  ):
    got = activation.classify_activation([path], deployment="self_hosted")
    assert got["level"] == level, path


def test_helper_newer_than_the_image_needs_an_image_when_agent_root_is_off(
  agent_sudo_off, image_scripts, tmp_path, monkeypatch,
):
  """Boot links only the image's scripts, so a helper the image does not have
  yet cannot arrive with a source-only update."""
  checkout = tmp_path / "checkout"
  (checkout / "backend" / "scripts").mkdir(parents=True)
  monkeypatch.setattr(activation, "CHECKOUT_DIR", checkout)
  _executable(checkout / "backend" / "scripts", "new-helper")
  _executable(checkout / "backend" / "scripts", "new_module.py", 0o644)

  for path, level in (
    ("backend/scripts/new-helper", "image_rebuild"),
    ("backend/scripts/new_module.py", "live"),
  ):
    got = activation.classify_activation([path], deployment="self_hosted")
    assert got["level"] == level, path


def test_linked_helper_stays_live_when_agent_root_is_on(image_scripts):
  _executable(image_scripts, "mapi")

  impact = activation.classify_activation(
    ["backend/scripts/mapi"], deployment="self_hosted",
  )

  assert impact["level"] == "live"
  assert activation.runs_from_image_when_agent_root_is_off("backend/scripts/mapi") is False


def test_linked_helper_rule_follows_the_entrypoint_loop():
  """Pin the classifier to the loop it mirrors: image directory, executable
  bit, and the entrypoint exclusion."""
  loop = (
    Path(__file__).resolve().parents[1] / "scripts" / "entrypoint.sh"
  ).read_text()

  assert "root_trusted_dir /data/platform/backend/scripts /app/scripts" in loop
  assert '[ -x "$_helper" ] || continue' in loop
  assert '[ "$_hname" = entrypoint.sh ] && continue' in loop
  assert str(activation.IMAGE_SCRIPTS_DIR) == "/app/scripts"


def test_every_executable_repo_helper_is_image_bound_when_agent_root_is_off(
  agent_sudo_off, image_scripts,
):
  """The image copies the repo's scripts, so each executable one the loop links
  must classify as image work (or by an earlier, stricter rule)."""
  scripts = Path(__file__).resolve().parents[1] / "scripts"
  names = sorted(
    path.name for path in scripts.iterdir()
    if path.is_file() and path.stat().st_mode & 0o111
  )
  assert "mapi" in names
  for name in names:
    _executable(image_scripts, name)
    level = activation.classify_activation(
      [f"backend/scripts/{name}"], deployment="self_hosted",
    )["level"]
    assert level != "live", name


def test_runtime_module_ownership_agrees_with_the_classifier():
  assert activation.runtime_module_is_image_owned("identity_broker.py") is False
  assert activation.runtime_module_is_image_owned("restart_ledger.py") is True
  assert activation.runtime_module_is_image_owned("anything_new.py") is True


def test_frontend_dependencies_apply_in_place_not_via_rebuild():
  # A frontend dependency bump is installed in place during Apply (npm ci) and
  # the shell is rebuilt live — it no longer forces a container/image rebuild,
  # mirroring the Python dependency precedent.
  for path in ("frontend/package.json", "frontend/package-lock.json"):
    for deployment in ("self_hosted", "railway"):
      impact = activation.classify_activation([path], deployment=deployment)
      assert impact["level"] == "live", (path, deployment)

  # It still contributes to the image dependency fingerprint (node_modules are
  # baked at image-build time), so a rebuild's image content stays reproducible.
  root = Path(__file__).resolve().parents[2]
  fingerprint = activation.dependency_fingerprint_paths(root)
  assert "frontend/package.json" in fingerprint
  assert "frontend/package-lock.json" in fingerprint

  # A frontend dep bump does not trigger the backend import probe.
  assert not activation.backend_import_probe_required(
    ["frontend/package-lock.json"],
  )

  # But a Dockerfile change in the same update still forces a rebuild.
  with_dockerfile = activation.classify_activation(
    ["frontend/package-lock.json", "Dockerfile"], deployment="self_hosted",
  )
  assert with_dockerfile["level"] == "image_rebuild"


def test_dependency_fingerprint_comes_from_the_image_rules():
  root = Path(__file__).resolve().parents[2]
  paths = activation.dependency_fingerprint_paths(root)

  assert paths == sorted({
    "Dockerfile",
    "backend/legacy_runtime/jose/__init__.py",
    "backend/legacy_runtime/verify_jose.py",
    "backend/requirements.lock",
    "backend/requirements.txt",
    "frontend/package-lock.json",
    "frontend/package.json",
    "backend/sqlite_runtime/build.sh",
    "backend/sqlite_runtime/verify.py",
  })


def test_sqlite_engine_changes_require_replacement_not_server_restart():
  for path in ("backend/sqlite_runtime/build.sh", "backend/sqlite_runtime/verify.py"):
    for deployment in ("railway", "self_hosted"):
      impact = activation.classify_activation([path], deployment=deployment)
      assert impact["required_actions"] == ["image_rebuild"]


def test_sqlite_fingerprint_tracks_build_inputs_not_generated_python_cache(tmp_path):
  sqlite = tmp_path / "backend/sqlite_runtime"
  cache = sqlite / "__pycache__"
  cache.mkdir(parents=True)
  (sqlite / "build.sh").write_text("#!/bin/bash\n")
  (sqlite / "verify.py").write_text("import sqlite3\n")
  (cache / "verify.cpython-312.pyc").write_bytes(b"generated")
  inputs = activation.dependency_fingerprint_paths(tmp_path)
  assert "backend/sqlite_runtime/build.sh" in inputs
  assert "backend/sqlite_runtime/verify.py" in inputs
  assert not any("__pycache__" in path for path in inputs)


def test_python_dependencies_require_a_reviewed_image():
  impact = activation.classify_activation(
    ["backend/requirements.lock"], deployment="self_hosted",
  )
  assert impact["level"] == "image_rebuild"
  assert any("Rebuild and replace" in line for line in impact["guidance"])

  # Backend code alongside the dependency change cannot weaken that boundary.
  mixed = activation.classify_activation(
    ["backend/requirements.txt", "backend/app/main.py"], deployment="self_hosted",
  )
  assert mixed["level"] == "image_rebuild"

  # But a Dockerfile change in the same update still forces a rebuild.
  with_dockerfile = activation.classify_activation(
    ["backend/requirements.txt", "Dockerfile"], deployment="self_hosted",
  )
  assert with_dockerfile["level"] == "image_rebuild"


def test_image_owned_python_dependencies_do_not_probe_the_old_runtime():
  assert not activation.backend_import_probe_required(["backend/requirements.lock"])


def test_only_image_owned_bootstrap_scripts_require_a_rebuild():
  assert activation.classify_activation([
    "backend/scripts/describe-tree.py",
  ])["level"] == "live"
  assert activation.classify_activation([
    "backend/scripts/rebuild_shell.sh",
  ])["level"] == "live"
  assert activation.classify_activation([
    "backend/scripts/pm-commit",
  ])["level"] == "server_restart"
  assert activation.classify_activation([
    "scripts/mobius-rebuild-host.py",
  ])["level"] == "live"


def test_optional_deploy_command_does_not_gate_in_product_updates():
  for deployment in ("self_hosted", "railway"):
    assert activation.classify_activation(
      ["scripts/deploy-prod.sh"], deployment=deployment,
    )["level"] == "live"
    for path, expected in (
      ("frontend/src/App.jsx", "live"),
      ("backend/app/main.py", "server_restart"),
      ("Dockerfile", "image_rebuild"),
    ):
      impact = activation.classify_activation(
        ["scripts/deploy-prod.sh", path], deployment=deployment,
      )
      assert impact["level"] == expected


def test_compatible_deployment_source_does_not_require_external_activation():
  cases = (
    ("self_hosted", "scripts/install-rebuild-helper.sh"),
    ("self_hosted", "scripts/mobius-rebuild-host.py"),
    ("self_hosted", "docker-compose.yml"),
    ("self_hosted", "docker-compose.prod.yml"),
    ("railway", "railway.toml"),
  )
  for deployment, path in cases:
    impact = activation.classify_activation([path], deployment=deployment)
    assert impact["level"] == "live", path
    assert impact["required_actions"] == [], path


def test_explicit_migration_markers_keep_external_activation_fail_closed():
  cases = (
    (
      "self_hosted", "deployment/self-hosted-helper.required",
      "host_maintenance",
    ),
    (
      "self_hosted", "deployment/self-hosted-topology.required",
      "container_recreate",
    ),
    (
      "railway", "deployment/railway-topology.required",
      "container_recreate",
    ),
    ("self_hosted", "Caddyfile", "proxy_reload"),
  )
  for deployment, path, expected in cases:
    impact = activation.classify_activation([path], deployment=deployment)
    assert impact["level"] == expected, path
    assert impact["required_actions"] == [expected], path
    if expected == "host_maintenance":
      guidance = " ".join(impact["guidance"])
      assert "sudo scripts/install-rebuild-helper.sh" in guidance
      assert "deploy-prod.sh" not in guidance


def test_deployment_migration_markers_apply_only_to_their_deployment():
  for deployment, ignored in (
    ("railway", "deployment/self-hosted-helper.required"),
    ("railway", "deployment/self-hosted-topology.required"),
    ("self_hosted", "deployment/railway-topology.required"),
  ):
    impact = activation.classify_activation(["Dockerfile", ignored], deployment=deployment)
    assert impact["required_actions"] == ["image_rebuild"], ignored


def test_bootstrap_allowlist_covers_entrypoint_app_script_references():
  root = Path(__file__).resolve().parents[2]
  entrypoint = (root / "backend/scripts/entrypoint.sh").read_text(
    encoding="utf-8",
  )
  referenced = set(re.findall(
    r"/app/scripts/([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)",
    entrypoint,
  ))
  # pm-commit is seeded from the image, then deliberately refreshed from the
  # live checkout by FastAPI startup; it needs one server restart, not an image.
  image_names = {Path(path).name for path in activation.IMAGE_BOOTSTRAP_SCRIPTS}
  assert referenced == (image_names - {"entrypoint.sh"}) | {"pm-commit"}
  assert activation.classify_activation([
    "backend/scripts/entrypoint.sh",
  ])["level"] == "image_rebuild"
  for name in referenced - {"pm-commit"}:
    assert activation.classify_activation([
      f"backend/scripts/{name}",
    ])["level"] == "image_rebuild", name


def test_image_inputs_cover_dependency_and_baked_runtime_paths(tmp_path):
  (tmp_path / "backend" / "runtime").mkdir(parents=True)
  (tmp_path / "backend" / "app").mkdir(parents=True)
  (tmp_path / "Dockerfile").write_text("FROM scratch\n")
  (tmp_path / "backend" / "requirements.lock").write_text("a==1\n")
  (tmp_path / "backend" / "runtime" / "broker.py").write_text("x = 1\n")
  (tmp_path / "backend" / "app" / "main.py").write_text("y = 2\n")

  paths = activation.image_input_paths(tmp_path)

  # Only existing files; the served backend app is not an image input.
  assert paths == [
    "Dockerfile", "backend/requirements.lock", "backend/runtime/broker.py",
  ]
  hashes = activation.image_input_hashes(tmp_path)
  assert set(hashes) == set(paths)
  assert all(len(value) == 64 for value in hashes.values())
  # Every input is a path the classifier already treats as image-owned.
  for path in paths:
    level = activation.classify_activation([path])["level"]
    assert level == activation.ActivationLevel.IMAGE_REBUILD.value


def test_image_work_never_subsumes_independent_deployment_actions():
  cases = [
    ('self_hosted', 'Caddyfile', 'proxy_reload'),
    (
      'self_hosted', 'deployment/self-hosted-topology.required',
      'container_recreate',
    ),
    (
      'self_hosted', 'deployment/self-hosted-helper.required',
      'host_maintenance',
    ),
    (
      'railway', 'deployment/railway-topology.required',
      'container_recreate',
    ),
  ]
  for deployment, path, external in cases:
    impact = activation.classify_activation(['Dockerfile', path], deployment=deployment)
    assert set(impact['required_actions']) == {'image_rebuild', external}
    assert activation.requires_agent_activation(impact)
  for deployment in ('self_hosted', 'railway'):
    ordinary = activation.classify_activation(
      ['Dockerfile', 'backend/app/main.py', 'backend/requirements.lock'], deployment=deployment,
    )
    assert set(ordinary['required_actions']) == {'image_rebuild', 'server_restart'}
    assert not activation.requires_agent_activation(ordinary)
    assert activation.classify_activation([], deployment=deployment)['required_actions'] == []

  for deployment, path in (
    ('self_hosted', 'docker-compose.yml'),
    ('self_hosted', 'scripts/mobius-rebuild-host.py'),
    ('railway', 'railway.toml'),
  ):
    compatible = activation.classify_activation(
      ['Dockerfile', path], deployment=deployment,
    )
    assert compatible['required_actions'] == ['image_rebuild'], path
    assert not activation.requires_agent_activation(compatible), path


def test_irrelevant_deployment_inputs_never_enter_required_actions():
  for deployment, ignored in [('railway', 'Caddyfile'), ('self_hosted', 'railway.toml')]:
    impact = activation.classify_activation(['Dockerfile', ignored], deployment=deployment)
    assert impact['required_actions'] == ['image_rebuild']
    assert not activation.requires_agent_activation(impact)
