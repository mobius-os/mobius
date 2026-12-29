"""Runtime files pinned to the same accepted revision as the compiled app.

The editable source tree is never a runtime fallback. SQLite's runtime_revision
is the publication pointer; preparing a tree does not make it live. Old trees
stay addressable for in-flight jobs; Apply and startup reclaim obsolete trees.
"""

from __future__ import annotations

import asyncio
import json
import fcntl
import hashlib
from dataclasses import dataclass
import os
import re
import shutil
import tempfile
from pathlib import Path

from app import app_git, app_page_code, app_python_env
from app.config import get_settings
from app.manifest_contract import (
  MANIFEST_MAX_BYTES,
  ManifestContractError,
  job_interpreter,
  static_asset_entries,
  validate_manifest_contract,
)


_SOURCE_MANIFEST = object()


class AppliedRuntimeUnavailable(RuntimeError):
  """The app has no usable explicitly accepted source revision."""


@dataclass(frozen=True)
class PreparedRuntime:
  root: Path
  revision: str


def _prepared(root: Path) -> PreparedRuntime:
  digest = hashlib.sha256()
  for path in sorted(root.rglob("*")):
    if path.is_file():
      relative = path.relative_to(root).as_posix().encode()
      executable = bool(path.stat().st_mode & 0o111)
      digest.update(relative + b"\0" + (b"x" if executable else b"-") + b"\0")
      digest.update(str(path.stat().st_size).encode() + b"\0")
      with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
          digest.update(chunk)
  return PreparedRuntime(root, digest.hexdigest())


def runtime_parent(app_id: int) -> Path:
  return Path(get_settings().data_dir) / "app-runtime" / str(int(app_id))


def _revision(value: str | None) -> str:
  if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
    raise AppliedRuntimeUnavailable("Apply this app before running its source files.")
  return value


def prepare_runtime(
  source_dir: Path,
  source_commit: str,
  *,
  static_assets: dict[str, bytes] | None = None,
  runtime_manifest: bytes | None | object = _SOURCE_MANIFEST,
) -> PreparedRuntime:
  """Prepare a detached accepted tree; publication is a later cheap rename."""
  revision = _revision(source_commit)
  cache = Path(get_settings().data_dir) / "app-runtime"
  cache.mkdir(parents=True, exist_ok=True)
  staged = Path(tempfile.mkdtemp(prefix=".staged-", dir=cache))
  try:
    app_git.materialize_tree(source_dir, revision, staged)
    if runtime_manifest is None:
      (staged / "mobius.json").unlink(missing_ok=True)
    elif runtime_manifest is not _SOURCE_MANIFEST:
      (staged / "mobius.json").write_bytes(runtime_manifest)
    if static_assets is None:
      # Bootstrap older accepted revisions without ever reading dirty files.
      # Local apply commits declared asset inputs before normalization. Store
      # generated outputs are supplied explicitly on install; bootstrap freezes
      # previously deployed outputs because Git intentionally omits them.
      manifest_path = staged / "mobius.json"
      manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
      static_assets = {}
      for destination, source in static_asset_entries(manifest.get("static_assets") or {}).items():
        path = staged / source
        if path.is_file():
          static_assets[destination] = path.read_bytes()
    for destination, content in static_assets.items():
      target = staged / "static" / destination
      if not target.resolve().is_relative_to(staged.resolve()):
        raise AppliedRuntimeUnavailable("Accepted static asset escapes its runtime tree.")
      target.parent.mkdir(parents=True, exist_ok=True)
      target.write_bytes(content)
    return _prepared(staged)
  except Exception as exc:
    shutil.rmtree(staged)
    if isinstance(exc, AppliedRuntimeUnavailable):
      raise
    raise AppliedRuntimeUnavailable("The accepted app revision could not be materialized.") from exc


def publish_runtime(app, staged: PreparedRuntime) -> Path:
  """Publish immutable bytes, then stage their pointer in the owning DB row."""
  target = runtime_parent(app.id) / staged.revision
  target.parent.mkdir(parents=True, exist_ok=True)
  try:
    staged.root.rename(target)
  except OSError:
    if not target.is_dir():
      raise
    shutil.rmtree(staged.root)
  app.runtime_revision = staged.revision
  return target


def runtime_root(app) -> Path:
  """Read the committed runtime pointer, never lazily adopt editable files."""
  revision = getattr(app, "runtime_revision", None)
  if revision is None:
    raise AppliedRuntimeUnavailable("This app has no frozen runtime baseline; Apply it before running its source files.")
  target = runtime_parent(app.id) / _revision(revision)
  if target.is_dir():
    return target
  if app.source_commit:
    # A lost cache may be reconstructed only if accepted inputs reproduce its
    # exact content address. Ignored Store outputs need explicit reinstallation.
    staged = prepare_runtime(Path(app.source_dir), app.source_commit)
    if staged.revision == revision:
      return publish_runtime(app, staged)
    shutil.rmtree(staged.root)
  raise AppliedRuntimeUnavailable("The frozen runtime files are missing; Apply the app to restore them.")


def _copy_deployed_files(source: Path, target: Path) -> None:
  shutil.copytree(source, target, dirs_exist_ok=True, symlinks=True,
                  ignore=shutil.ignore_patterns(".git"))
  # Match the Git materializer: never keep links into editable or private data.
  for path in target.rglob("*"):
    if path.is_symlink():
      link = os.readlink(path)
      path.unlink()
      path.write_text(link)


def bootstrap_legacy_runtimes(db) -> tuple[int, list[str]]:
  """Freeze pre-isolation deployed files once, before startup admits writers.

  Known commits supply scripts and their siblings. The old static/ directory
  is a deployed-output baseline because Git deliberately excludes generated
  assets. Apps without a recorded commit freeze their full deployed source.
  Neither baseline claims to reconstruct a historical Apply.

  The receipt is created before copying: after any partial failure, later
  boots must not silently promote possibly edited files. Explicit Apply
  repairs a missing baseline through the ordinary accepted-revision path.
  """
  from app import models

  cache = Path(get_settings().data_dir) / "app-runtime"
  cache.mkdir(parents=True, exist_ok=True)
  receipt = cache / "legacy-baseline-migration.json"
  try:
    handle = receipt.open("x", encoding="utf-8")
  except FileExistsError:
    return 0, []
  rows = db.query(models.App).all()
  with handle:
    json.dump({"schema": 1, "app_ids": [app.id for app in rows]}, handle)
    handle.flush()
    os.fsync(handle.fileno())
  migrated = 0
  warnings = []
  for app in rows:
    source = Path(app.source_dir)
    staged = None
    try:
      if getattr(app, "runtime_revision", None) is not None:
        continue
      if not source.is_dir() or source.is_symlink():
        raise AppliedRuntimeUnavailable("source directory is missing or a symlink")
      if app.source_commit:
        staged = prepare_runtime(source, app.source_commit).root
        # Synthetic Store repositories may omit the manifest too. Before
        # isolation these exact deployed declarations owned job discovery.
        deployed_manifest = source / "mobius.json"
        if deployed_manifest.is_file() and not deployed_manifest.is_symlink():
          shutil.copyfile(deployed_manifest, staged / "mobius.json")
        live_static = source / "static"
        if live_static.is_symlink():
          raise AppliedRuntimeUnavailable("deployed static directory is a symlink")
        if live_static.is_dir():
          _copy_deployed_files(live_static, staged / "static")
      else:
        staged = Path(tempfile.mkdtemp(prefix=".legacy-", dir=cache))
        _copy_deployed_files(source, staged)
      # This ignored owner declaration governed the pre-upgrade schedule.
      # Preserve it in the frozen baseline; later API changes write numeric
      # owner data instead and win over this migration-only fallback.
      declaration = source / "init-cron.sh"
      if declaration.is_file() and not declaration.is_symlink():
        shutil.copyfile(declaration, staged / "init-cron.sh")
      previous_updated = app.updated_at
      publish_runtime(app, _prepared(staged))
      staged = None
      # Runtime migration is not a user edit and must not reorder every app.
      from sqlalchemy.orm.attributes import flag_modified
      app.updated_at = previous_updated
      flag_modified(app, "updated_at")
      db.commit()
      migrated += 1
    except Exception as exc:
      db.rollback()
      warnings.append(f"app {app.id} deployed runtime baseline: {exc}")
    finally:
      if staged is not None:
        shutil.rmtree(staged)
  return migrated, warnings


def _accepted_manifest(app) -> dict | None:
  """The manifest frozen with the app's accepted runtime, or None without one."""
  manifest_path = runtime_root(app) / "mobius.json"
  if manifest_path.is_symlink() or not manifest_path.is_file():
    return None
  with manifest_path.open("rb") as handle:
    raw = handle.read(MANIFEST_MAX_BYTES + 1)
  if len(raw) > MANIFEST_MAX_BYTES:
    raise ManifestContractError("Manifest exceeds the size limit.")
  manifest = json.loads(raw)
  return manifest if isinstance(manifest, dict) else None


def adopt_accepted_creations(db) -> tuple[int, list[str]]:
  """Pick up ``contributes.creations`` accepted by a Möbius that did not know it.

  That host left the declaration out of the stored contract, so an app updated
  before the platform would list nothing until its next update. It grants no
  access and only an accepted runtime is read. A bad one is retried next boot.
  """
  from app import app_contributions, models
  from app.app_capabilities import CONTRACT_SCHEMA
  from sqlalchemy.orm.attributes import flag_modified

  adopted = 0
  warnings: list[str] = []
  for app in db.query(models.App).all():
    contract = app.capability_contract
    if (not isinstance(contract, dict) or contract.get("schema") != CONTRACT_SCHEMA
        or app_contributions.from_contract(contract)["creations"]):
      continue
    try:
      declared = app_contributions.normalize(_accepted_manifest(app) or {})
      if not declared or not declared.get("creations"):
        continue
      previous_updated = app.updated_at
      app.capability_contract = {**contract, "contributes": {
        **app_contributions.from_contract(contract), "creations": declared["creations"]}}
      app.updated_at = previous_updated
      flag_modified(app, "updated_at")
      db.commit()
      adopted += 1
    except Exception as exc:
      db.rollback()
      warnings.append(f"app {app.id} accepted creations declaration: {exc}")
  return adopted, warnings


def migrate_accepted_service_contracts(db) -> tuple[int, list[str]]:
  """Adopt service declarations accepted by the previous platform version.

  App updates can land before the platform version that understands services.
  That older host freezes the reviewed manifest and entrypoint but cannot add
  the service to its normalized capability contract. Read only that immutable
  runtime here, then add only the newly understood declaration. Existing
  contract fields remain authoritative, and an invalid runtime stays inactive
  and is retried on the next boot instead of falling back to editable source.
  """
  from app import models
  from app.app_capabilities import CONTRACT_SCHEMA, contract_from_manifest
  from sqlalchemy.orm.attributes import flag_modified

  migrated = 0
  warnings: list[str] = []
  for app in db.query(models.App).all():
    contract = app.capability_contract
    if (
      not isinstance(contract, dict)
      or contract.get("schema") != CONTRACT_SCHEMA
      or "service" in contract
    ):
      continue
    try:
      manifest = _accepted_manifest(app)
      if manifest is None or manifest.get("service") is None:
        continue
      validate_manifest_contract(manifest)
      service = contract_from_manifest(manifest).get("service")
      if not isinstance(service, dict):
        raise ManifestContractError("Manifest service declaration is invalid.")
      previous_updated = app.updated_at
      app.capability_contract = {**contract, "service": service}
      app.updated_at = previous_updated
      flag_modified(app, "updated_at")
      db.commit()
      migrated += 1
    except Exception as exc:
      db.rollback()
      warnings.append(f"app {app.id} accepted service declaration: {exc}")
  return migrated, warnings


def migrate_legacy_job_declarations(db) -> tuple[int, list[str]]:
  """Make every accepted pre-contract job declare its interpreter.

  Before 2026-09-12, a missing shebang meant Bash. Copy the immutable accepted
  runtime, make that historical choice explicit in its bytes, and advance the
  app's content-addressed pointer. A crash is safe to retry because the source is an
  accepted runtime, never the editable app tree. Every boot scans all rows,
  including tombstones, so restoring an older accepted pointer reopens this
  idempotent cutover instead of trusting a receipt from unrelated app IDs.
  """
  from app import models

  cache = Path(get_settings().data_dir) / "app-runtime"
  cache.mkdir(parents=True, exist_ok=True)
  migrated = 0
  warnings: list[str] = []
  # Tombstones remain recoverable installed apps during their retention window;
  # migrate them too so a later recovery cannot revive the retired contract.
  for app in db.query(models.App).all():
    staged = None
    try:
      source = runtime_root(app)
      manifest_path = source / "mobius.json"
      if not manifest_path.is_file() or manifest_path.is_symlink():
        continue
      manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
      schedule = manifest.get("schedule")
      job_name = schedule.get("job") if isinstance(schedule, dict) else None
      if not isinstance(job_name, str) or not job_name:
        continue
      job = source / job_name
      if job.is_symlink() or not job.is_file():
        raise AppliedRuntimeUnavailable(
          f"accepted schedule job is missing ({job_name})"
        )
      content = job.read_bytes()
      add_shebang = False
      try:
        job_interpreter(content)
      except ManifestContractError as exc:
        if "missing a shebang" not in str(exc):
          raise AppliedRuntimeUnavailable(str(exc)) from exc
        add_shebang = True
      if not add_shebang:
        continue

      staged = Path(tempfile.mkdtemp(prefix=".job-shebang-", dir=cache))
      shutil.copytree(source, staged, dirs_exist_ok=True, symlinks=True)
      target = staged / job_name
      target.write_bytes(b"#!/usr/bin/env bash\n" + content)
      previous_updated = app.updated_at
      publish_runtime(app, _prepared(staged))
      staged = None
      from sqlalchemy.orm.attributes import flag_modified
      app.updated_at = previous_updated
      flag_modified(app, "updated_at")
      db.commit()
      migrated += 1
    except Exception as exc:
      db.rollback()
      warnings.append(f"app {app.id} schedule job declaration: {exc}")
    finally:
      if staged is not None:
        shutil.rmtree(staged)

  return migrated, warnings


def hold_runtime(app_id: int, *, nonblocking: bool = False):
  """Pin accepted runtime files while any reader is still using them."""
  parent = Path(get_settings().data_dir) / "run" / "app-runtime-readers"
  parent.mkdir(parents=True, exist_ok=True)
  handle = (parent / f"{int(app_id)}.lock").open("a")
  try:
    fcntl.flock(handle, fcntl.LOCK_SH | (fcntl.LOCK_NB if nonblocking else 0))
    return handle
  except BaseException:
    handle.close()
    raise


async def hold_runtime_async(app_id: int):
  """Wait for a read pin without blocking the event loop or a worker thread."""
  while True:
    try:
      return hold_runtime(app_id, nonblocking=True)
    except BlockingIOError:
      await asyncio.sleep(0.05)


def prune_runtime(app, *, previous_revision: str | None = None) -> int:
  """Bound full-tree copies and the Python envs only they reference.

  Nothing an active reader needs is removed.

  The existing single-flight job lock covers job-context lookup AND child
  lifetime, so pruning cannot race a job that has not published its path yet.
  Static responses and app services use a short shared read pin. A busy app
  defers cleanup to the next Apply or startup rather than interrupting work.
  """
  parent = runtime_parent(app.id)
  if not parent.is_dir():
    return 0
  handles = []
  try:
    for namespace in ("app-job-locks", "app-runtime-readers"):
      lock_dir = Path(get_settings().data_dir) / "run" / namespace
      lock_dir.mkdir(parents=True, exist_ok=True)
      handle = (lock_dir / f"{int(app.id)}.lock").open("a")
      handles.append(handle)
      try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except BlockingIOError:
        return 0
    current = getattr(app, "runtime_revision", None)
    if current is None:
      return 0
    current = _revision(current)
    roots = [child for child in parent.iterdir() if child.is_dir() and not child.is_symlink()
             and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}|legacy", child.name)]
    keep = {current}
    if previous_revision is not None:
      keep.add(_revision(previous_revision))
    else:
      older = sorted((root for root in roots if root.name != current),
                     key=lambda root: root.stat().st_mtime_ns, reverse=True)
      if older:
        keep.add(older[0].name)
    removed = 0
    for root in roots:
      if root.name not in keep:
        shutil.rmtree(root)
        removed += 1
    app_page_code.prune(parent, keep)
    # These same locks pin every process that runs from an app env.
    app_python_env.prune_envs(
      get_settings().data_dir, app.id,
      [root for root in roots if root.name in keep],
    )
    return removed
  finally:
    for handle in reversed(handles):
      handle.close()
