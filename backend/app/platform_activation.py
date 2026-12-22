"""Classify platform source changes by the deployment action they require.

This module is intentionally dependency-free.  The running updater imports it,
and ``scripts/test-image-fingerprint.sh`` executes its small CLI so image inputs
and owner-facing update semantics cannot grow separate path tables.
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Iterable, Literal, TypedDict


class ActivationLevel(str, Enum):
  """Ordered activation boundary for a changed platform path."""

  LIVE = "live"
  SERVER_RESTART = "server_restart"
  PROXY_RELOAD = "proxy_reload"
  CONTAINER_RECREATE = "container_recreate"
  IMAGE_REBUILD = "image_rebuild"
  HOST_MAINTENANCE = "host_maintenance"


LEVEL_ORDER = {
  level: index for index, level in enumerate(ActivationLevel)
}
DeploymentKind = Literal["railway", "self_hosted"]
DeploymentScope = Literal["all", "railway", "self_hosted"]


class ActivationReason(TypedDict):
  """One independently actionable reason within a platform update."""

  code: str
  summary: str
  paths: list[str]


class PlatformActivationImpact(TypedDict):
  """Independent activation requirements plus an ordered summary, not coverage proof."""

  level: str
  required_actions: list[str]
  deployment: DeploymentKind
  reasons: list[ActivationReason]
  guidance: list[str]


@dataclass(frozen=True)
class _Rule:
  code: str
  level: ActivationLevel
  summary: str
  exact: tuple[str, ...] = ()
  prefixes: tuple[str, ...] = ()
  deployment: DeploymentScope = "all"
  dependency_fingerprint: bool = False

  def matches(self, path: str) -> bool:
    return path in self.exact or any(path.startswith(prefix) for prefix in self.prefixes)


def _normalize_path(path: str) -> str:
  normalized = path.strip()
  return normalized[2:] if normalized.startswith("./") else normalized


# These scripts run from the protected ``/app/scripts`` image tree before the
# served ``/data/platform`` checkout can own execution.  Keep this allowlist in
# sync with absolute ``/app/scripts/<name>`` references in entrypoint.sh.  The
# rest of backend/scripts is linked from the live checkout and takes effect on
# its next invocation, so classifying the whole directory as image-bound turns
# ordinary maintenance work into unnecessary container replacements.
IMAGE_BOOTSTRAP_SCRIPTS = (
  "backend/scripts/agent_sudo.sh",
  "backend/scripts/entrypoint.sh",
  "backend/scripts/init-cron-scaffold.sh",
  "backend/scripts/init_agent_context.py",
  "backend/scripts/init_chat_summaries.py",
  "backend/scripts/init_data_repo.py",
  "backend/scripts/migrate-app-rename.sh",
  "backend/scripts/self-reminders-dispatch.sh",
)


# entrypoint.sh executes app.platform_boot from /app/platform-baked before it
# may trust the served checkout. Include package initialization and the boot
# transaction's import closure, not all backend modules. These modules also
# have served uses, so their changed imports still need the backend probe.
IMAGE_PLATFORM_BOOT_MODULES = (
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


# The self-hosted helper's migration marker: a release that raises the protocol
# it holds needs the host installer run again (see deployment_control).
HOST_HELPER_REQUIREMENT_PATH = "deployment/self-hosted-helper.required"

# A protected-runtime module the frozen launcher starts from the served
# checkout is ordinary source: the served bytes are what run, so an ordinary
# restart reloads them. Every other file under ``backend/runtime`` stays
# image-owned (see the broad ``baked_runtime`` rule below), so a newly added
# module there still defaults to needing a new image. Keep this allowlist in
# sync with ``SERVED_MODULES`` in ``backend/runtime/served_runtime_launcher.py``.
_SERVED_RUNTIME_MODULE_RULE = _Rule(
  "served_runtime_module",
  ActivationLevel.SERVER_RESTART,
  "This protected-runtime module runs from the served checkout; restart "
  "Möbius to reload it.",
  exact=("backend/runtime/identity_broker.py",),
)

# What the same paths mean once the launcher runs the image copy (agent root
# disabled): a served edit is never loaded, so only a new image changes them.
_IMAGE_RUN_RUNTIME_MODULE_RULE = _Rule(
  "image_run_runtime_module",
  ActivationLevel.IMAGE_REBUILD,
  "Agent root is disabled, so this protected-runtime module runs from the "
  "image, not the served checkout; a restart does not load an edit to it.",
  exact=_SERVED_RUNTIME_MODULE_RULE.exact,
)

# Where the image keeps the scripts boot links into ``/usr/local/bin`` once
# agent root is disabled (see the helper loop in ``entrypoint.sh``).
IMAGE_SCRIPTS_DIR = Path("/app/scripts")

# The served platform checkout, where a helper the image does not have yet
# first appears.
CHECKOUT_DIR = Path(os.environ.get("MOBIUS_PLATFORM_DIR", "/data/platform"))

_LIVE_MAINTENANCE_RULE = _Rule(
  "live_maintenance_tooling",
  ActivationLevel.LIVE,
  "Maintenance tooling is executed from the live platform checkout.",
  prefixes=("backend/scripts/",),
)

# Boot links these from ``IMAGE_SCRIPTS_DIR`` instead of the checkout when
# agent root is disabled, so a served edit never changes the command that runs.
_IMAGE_LINKED_HELPER_RULE = _Rule(
  "image_linked_helper",
  ActivationLevel.IMAGE_REBUILD,
  "Agent root is disabled, so this helper command is linked from the image, "
  "not the served checkout; a restart does not load an edit to it.",
  prefixes=("backend/scripts/",),
)

# Ordered first-match rules.  Narrow baked/deployment inputs precede the broad
# backend runtime rule.  A path may require only one owning activation boundary;
# mixed updates still report every distinct rule they touch.
_RULES = (
  # Host-owned source is backward-compatible unless a release also advances
  # the matching explicit migration marker.  The installed helper and frozen
  # topology remain authoritative for existing installations; new installs and
  # later intentional host refreshes consume the newer reference source.  See
  # scripts/CONTAINER-REBUILD.md for the compatibility contract.
  _Rule(
    "host_helper_migration",
    ActivationLevel.HOST_MAINTENANCE,
    "This release requires a newer self-hosted replacement helper.",
    exact=(HOST_HELPER_REQUIREMENT_PATH,),
    deployment="self_hosted",
  ),
  _Rule(
    "self_hosted_topology_migration",
    ActivationLevel.CONTAINER_RECREATE,
    "This release requires a self-hosted topology migration.",
    exact=("deployment/self-hosted-topology.required",),
    deployment="self_hosted",
  ),
  _Rule(
    "railway_topology_migration",
    ActivationLevel.CONTAINER_RECREATE,
    "This release requires a Railway topology migration.",
    exact=("deployment/railway-topology.required",),
    deployment="railway",
  ),
  _Rule(
    "host_operator_tooling",
    ActivationLevel.LIVE,
    "Compatible host-helper source changed. Launcher installs adopt the new "
    "worker after the next replacement; fixed helpers on a later refresh.",
    exact=(
      "scripts/install-rebuild-helper.sh",
      "scripts/mobius-rebuild-host.py",
      "scripts/mobius-rebuild-launcher.py",
    ),
    deployment="self_hosted",
  ),
  _Rule(
    "container_image_definition",
    ActivationLevel.IMAGE_REBUILD,
    "The container image definition changed.",
    exact=("Dockerfile",),
    dependency_fingerprint=True,
  ),
  _Rule(
    "container_build_context",
    ActivationLevel.IMAGE_REBUILD,
    "The container build context changed.",
    exact=(".dockerignore",),
  ),
  _Rule(
    "python_dependencies",
    ActivationLevel.IMAGE_REBUILD,
    "Python dependencies changed; use a reviewed replacement image.",
    exact=("backend/requirements.txt", "backend/requirements.lock"),
    dependency_fingerprint=True,
  ),
  _Rule(
    "frontend_dependencies",
    ActivationLevel.LIVE,
    "Frontend dependencies changed; Apply installs them in place and rebuilds "
    "the shell — no image rebuild.",
    exact=("frontend/package.json", "frontend/package-lock.json"),
    dependency_fingerprint=True,
  ),
  _Rule(
    "sqlite_runtime",
    ActivationLevel.IMAGE_REBUILD,
    "The image-installed SQLite engine changed.",
    exact=("backend/sqlite_runtime/build.sh", "backend/sqlite_runtime/verify.py"),
    dependency_fingerprint=True,
  ),
  _Rule(
    "legacy_python_runtime",
    ActivationLevel.IMAGE_REBUILD,
    "The image-installed compatibility runtime changed.",
    prefixes=("backend/legacy_runtime/",),
    dependency_fingerprint=True,
  ),
  # Protected-runtime modules the frozen launcher starts from the served
  # checkout: ordinary source, defined above.
  _SERVED_RUNTIME_MODULE_RULE,
  _Rule(
    "baked_runtime",
    ActivationLevel.IMAGE_REBUILD,
    "Baked scripts, supervisors, or protected-file rules changed.",
    exact=("protected-files.txt", "backend/runtime", *IMAGE_BOOTSTRAP_SCRIPTS),
    prefixes=(
      "backend/runtime/",
      "backend/static/",
    ),
  ),
  _Rule(
    "baked_platform_boot",
    ActivationLevel.IMAGE_REBUILD,
    "The image-owned startup transaction changed; restarting the server "
    "does not reload its baked copy.",
    exact=IMAGE_PLATFORM_BOOT_MODULES,
  ),
  _Rule(
    "platform_skill_templates",
    ActivationLevel.SERVER_RESTART,
    "Platform skill templates changed; the server applies them to installed "
    "skills when it starts.",
    exact=("backend/scripts/init_skills.py",),
    prefixes=("backend/scripts/seed-skills/",),
  ),
  _Rule(
    "self_hosted_topology_source",
    ActivationLevel.LIVE,
    "Compatible self-hosted topology defaults changed for new installations.",
    exact=("docker-compose.yml", "docker-compose.prod.yml"),
    deployment="self_hosted",
  ),
  _Rule(
    "railway_topology_source",
    ActivationLevel.LIVE,
    "Compatible Railway deployment defaults changed for new deployments.",
    exact=("railway.toml",),
    deployment="railway",
  ),
  _Rule(
    "self_hosted_proxy",
    ActivationLevel.PROXY_RELOAD,
    "The self-hosted Caddy routing or TLS policy changed.",
    exact=("Caddyfile",),
    deployment="self_hosted",
  ),
  _Rule(
    "commit_launcher",
    ActivationLevel.SERVER_RESTART,
    "The commit launcher changed and is refreshed during server startup.",
    exact=("backend/scripts/pm-commit",),
  ),
  _LIVE_MAINTENANCE_RULE,
  _Rule(
    "backend_development_source",
    ActivationLevel.LIVE,
    "Backend tests and evaluation tooling do not alter the running server.",
    exact=(
      "backend/pyproject.toml",
      "backend/requirements-static.txt",
      "backend/test_app_fixtures.py",
    ),
    prefixes=("backend/tests/", "backend/memeval/"),
  ),
  _Rule(
    "server_runtime",
    ActivationLevel.SERVER_RESTART,
    "Server runtime code or the cached agent constitution changed.",
    exact=("backend", "backend/app", "skill/core.md"),
    prefixes=("backend/",),
  ),
)


def deployment_kind(environ: dict[str, str] | None = None) -> DeploymentKind:
  """Detect Railway without inventing a generic provider-control contract."""
  env = os.environ if environ is None else environ
  railway_markers = (
    "RAILWAY_PROJECT_ID",
    "RAILWAY_SERVICE_ID",
    "RAILWAY_ENVIRONMENT_ID",
    "RAILWAY_DEPLOYMENT_ID",
    "RAILWAY_PUBLIC_DOMAIN",
  )
  on_railway = any((env.get(key) or "").strip() for key in railway_markers)
  return "railway" if on_railway else "self_hosted"


def agent_root_disabled() -> bool:
  """Whether the operator turned the agent's root off (``MOBIUS_AGENT_SUDO=0``).

  The frozen launcher cannot import app code, so it keeps its own copy of this
  one-line reading; ``test_served_runtime_launcher`` pins the two together.
  """
  return os.environ.get("MOBIUS_AGENT_SUDO") == "0"


def _rule_for_path(path: str) -> _Rule | None:
  normalized = _normalize_path(path)
  return next((rule for rule in _RULES if rule.matches(normalized)), None)


def _is_image_linked_helper(path: str) -> bool:
  """Whether boot links this script from the image when agent root is off.

  Mirrors the helper loop in ``entrypoint.sh``: a direct child of the image's
  scripts directory that is executable, except ``entrypoint.sh`` itself. A
  helper newer than the image has no image copy yet, so the checkout's mode
  says whether the next image will link it.
  ``pm-commit`` and the bootstrap scripts have their own earlier rules, so
  only a path the live-tooling rule would claim reaches this check.
  """
  directory, _, name = path.rpartition("/")
  if directory != "backend/scripts" or name == "entrypoint.sh":
    return False
  script = IMAGE_SCRIPTS_DIR / name
  if not script.exists():
    script = CHECKOUT_DIR / path
  return script.is_file() and os.access(script, os.X_OK)


def _rule_for_activation(path: str) -> _Rule | None:
  """The rule that says what activates a change to ``path`` on this host.

  Differs from ``_rule_for_path`` only when agent root is disabled and boot
  runs the image copy of a path that is otherwise served source: the broker
  module the launcher starts, and the helper commands linked into
  ``/usr/local/bin``. A served edit to those is never loaded, so only a new
  image changes them. ``path_is_image_owned`` deliberately keeps using
  ``_rule_for_path``: the image's recorded input hashes are built without this
  switch and must keep the same path set.
  """
  rule = _rule_for_path(path)
  if not agent_root_disabled():
    return rule
  if rule is _SERVED_RUNTIME_MODULE_RULE:
    return _IMAGE_RUN_RUNTIME_MODULE_RULE
  if rule is _LIVE_MAINTENANCE_RULE and _is_image_linked_helper(path):
    return _IMAGE_LINKED_HELPER_RULE
  return rule


def runs_from_image_when_agent_root_is_off(path: str) -> bool:
  """Whether boot runs the image copy of ``path`` only because agent root is off."""
  return _rule_for_activation(path) is not _rule_for_path(path)


def runtime_module_is_image_owned(relative_name: str) -> bool:
  """Whether a protected-runtime module must still come verbatim from the image.

  Modules the frozen launcher starts from the served checkout are ordinary
  source, so a served/image difference there is expected rather than a fault.
  That holds with agent root disabled too: the build record never carried the
  broker, so a local broker edit is not image damage (activation reports it as
  needing an image through ``_rule_for_activation``).
  Everything else under ``backend/runtime`` stays image-owned.
  """
  return path_is_image_owned(f"backend/runtime/{relative_name}")


def backend_import_probe_required(paths: Iterable[str]) -> bool:
  """Whether changed source can alter imports in a fresh FastAPI process."""
  for path in paths:
    normalized = _normalize_path(path)
    rule = _rule_for_path(normalized)
    if (
      rule
      and (rule.level is ActivationLevel.SERVER_RESTART
           or normalized in IMAGE_PLATFORM_BOOT_MODULES)
      and normalized != "skill/core.md"
    ):
      return True
  return False


def _applies(rule: _Rule, deployment: DeploymentKind) -> bool:
  return rule.deployment == "all" or rule.deployment == deployment


def guidance_for(level: ActivationLevel, deployment: DeploymentKind) -> str:
  if level is ActivationLevel.LIVE:
    return (
      "No deployment action is required; live source is rebuilt or read on "
      "demand, while compatible deployment reference changes leave the "
      "installed external configuration unchanged."
    )
  if level is ActivationLevel.SERVER_RESTART:
    return "Restart Möbius after Apply so the running server loads the new source."
  if deployment == "railway":
    if level is ActivationLevel.CONTAINER_RECREATE:
      return (
        "Apply updates the checkout, but finish this change in Railway: an "
        "in-product restart or image rebuild cannot apply deployment configuration."
      )
    if level is ActivationLevel.IMAGE_REBUILD:
      return (
        "Möbius will rebuild Railway to this pinned GHCR image and restore "
        "the previous container if verification fails."
      )
  else:
    if level is ActivationLevel.PROXY_RELOAD:
      return (
        "Refresh the host checkout, then reload Caddy; restarting Möbius "
        "does not reload the proxy."
      )
    if level is ActivationLevel.CONTAINER_RECREATE:
      return (
        "Apply this with scripts/deploy-prod.sh on the host — it recreates from "
        "the current Compose files with the canonical env-file. Never hand-run "
        "docker compose against the live instance: it recreates the container "
        "this agent runs in (stranding the turn mid-recreate) and, without the "
        "canonical env-file, drifts SECRET_KEY and logs every session out. The "
        "in-product Settings replacement swaps the image on a frozen Compose "
        "topology and will not apply Compose changes."
      )
    if level is ActivationLevel.IMAGE_REBUILD:
      return (
        "Rebuild and replace through the in-product Settings container "
        "replacement or scripts/deploy-prod.sh on the host; do not hand-run "
        "docker build/compose against the live instance."
      )
    if level is ActivationLevel.HOST_MAINTENANCE:
      return (
        "Update the Möbius checkout on your host, then run "
        "sudo scripts/install-rebuild-helper.sh there to update the installed "
        "Settings update helper. Restarting Möbius does not update that helper."
      )
  return "Complete this deployment action outside Möbius; an in-product restart is insufficient."


def classify_activation(
  paths: Iterable[str], *, deployment: DeploymentKind | None = None,
  served_restart_paths: Iterable[str] = (),
) -> PlatformActivationImpact:
  """Classify independent actions. ``served_restart_paths`` names dual-use
  boot modules whose official image input has already been proved satisfied;
  it is supplied only by the updater's marker/served-diff provenance seam.
  """
  active_deployment = deployment or deployment_kind()
  grouped: dict[str, tuple[_Rule | None, list[str]]] = {}
  for raw_path in paths:
    path = _normalize_path(raw_path)
    if not path:
      continue
    rule = _rule_for_activation(path)
    key = rule.code if rule else "live_source"
    if key not in grouped:
      grouped[key] = (rule, [])
    grouped[key][1].append(path)

  served_boot = sorted({
    _normalize_path(path) for path in served_restart_paths
    if _normalize_path(path) in IMAGE_PLATFORM_BOOT_MODULES
  })

  reasons: list[ActivationReason] = []
  action_levels: set[ActivationLevel] = set()
  for code, (rule, grouped_paths) in grouped.items():
    level = rule.level if rule else ActivationLevel.LIVE
    if rule is not None and not _applies(rule, active_deployment):
      continue
    if level is not ActivationLevel.LIVE:
      action_levels.add(level)
    reasons.append(ActivationReason(
      code=code,
      summary=(
        rule.summary
        if rule
        else "These files are rebuilt, read on demand, or do not affect the running installation."
      ),
      paths=sorted(set(grouped_paths)),
    ))

  if served_boot:
    action_levels.add(ActivationLevel.SERVER_RESTART)
    reasons.append(ActivationReason(
      code="served_boot_module",
      summary="The image runs the official boot module; restart the server to load its served source.",
      paths=served_boot,
    ))

  required_level = max(
    action_levels,
    default=ActivationLevel.LIVE,
    key=LEVEL_ORDER.get,
  )
  ordered_actions = sorted(action_levels, key=LEVEL_ORDER.get)
  guidance = [guidance_for(level, active_deployment) for level in ordered_actions]
  if not guidance:
    guidance = [guidance_for(ActivationLevel.LIVE, active_deployment)]

  return PlatformActivationImpact(
    level=required_level.value,
    required_actions=[action.value for action in ordered_actions],
    deployment=active_deployment,
    reasons=reasons,
    guidance=guidance,
  )


def requires_agent_activation(impact: PlatformActivationImpact) -> bool:
  """Image replacement cannot apply external topology or proxy/controller work."""
  routine = {
    ActivationLevel.SERVER_RESTART.value,
    ActivationLevel.IMAGE_REBUILD.value,
  }
  return any(action not in routine for action in impact["required_actions"])


def dependency_fingerprint_paths(root: Path) -> list[str]:
  """Enumerate the image dependency inputs declared by the classifier."""
  paths: set[str] = set()
  for rule in _RULES:
    if not rule.dependency_fingerprint:
      continue
    paths.update(rule.exact)
    for prefix in rule.prefixes:
      base = root / prefix
      if base.is_file():
        paths.add(prefix.rstrip("/"))
      elif base.is_dir():
        paths.update(
          str(path.relative_to(root))
          for path in base.rglob("*")
          if path.is_file()
        )
  return sorted(paths)


def path_is_image_owned(relative: str) -> bool:
  """Whether the first matching rule still makes this path image-owned.

  A broad prefix rule must not claim a path a narrower rule has already moved
  to served source.
  """
  rule = _rule_for_path(relative)
  return bool(rule and rule.level is ActivationLevel.IMAGE_REBUILD)


def image_input_paths(root: Path) -> list[str]:
  """Every source path the container image bakes in, as it exists in ``root``.

  The dependency inputs plus the baked runtime/bootstrap tree: exactly the
  paths whose change the classifier says needs a new image. Hashing them at build time and again at
  runtime answers "does the running image still match this source?" directly,
  instead of remembering which update touched what.
  """
  paths: set[str] = set(dependency_fingerprint_paths(root))
  for rule in _RULES:
    if rule.level is not ActivationLevel.IMAGE_REBUILD or rule.dependency_fingerprint:
      continue
    for exact in rule.exact:
      if (root / exact).is_file() and path_is_image_owned(exact):
        paths.add(exact)
    for prefix in rule.prefixes:
      base = root / prefix
      if base.is_dir():
        paths.update(
          str(path.relative_to(root))
          for path in base.rglob("*")
          if path.is_file() and path_is_image_owned(str(path.relative_to(root)))
        )
  return sorted(path for path in paths if (root / path).is_file())


def image_input_hashes(root: Path) -> dict[str, str]:
  import hashlib

  return {
    path: hashlib.sha256((root / path).read_bytes()).hexdigest()
    for path in image_input_paths(root)
  }


def _main() -> int:
  parser = argparse.ArgumentParser()
  parser.add_argument("root", type=Path)
  parser.add_argument(
    "--hashes", action="store_true",
    help="print the image input hashes as JSON instead of the fingerprint paths",
  )
  args = parser.parse_args()
  root = args.root.resolve()
  if args.hashes:
    import json

    print(json.dumps(image_input_hashes(root), sort_keys=True))
    return 0
  for path in dependency_fingerprint_paths(root):
    print(path)
  return 0


if __name__ == "__main__":
  raise SystemExit(_main())
