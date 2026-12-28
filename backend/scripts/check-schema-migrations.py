#!/usr/bin/env python3
"""Dependency-free guard for append-only schema-migration history.

Published migrations are frozen: never edited, reordered or renumbered. Only
those at or below the upgrade floor (``FLOOR_MIGRATIONS`` in
``backend/app/data_floor.py``) may be deleted, once published databases meet
it, and the floor itself only grows (COMPATIBILITY.md, "Raising the upgrade
floor").
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "backend" / "app" / "schema_migrations.py"
SOURCE_REPO_PATH = SOURCE.relative_to(ROOT)
FLOOR = ROOT / "backend" / "app" / "data_floor.py"
FLOOR_REPO_PATH = FLOOR.relative_to(ROOT)
HISTORY = ROOT / "backend" / "tests" / "fixtures" / "migration_history.json"
HISTORY_FORMAT = 3
HISTORY_HASH_KIND = "migration-owned-ast-v1"


def fail(message: str) -> None:
  print(f"schema-migrations: {message}", file=sys.stderr)
  raise SystemExit(1)


def _definitions(module: ast.Module) -> dict[str, ast.AST]:
  definitions: dict[str, ast.AST] = {}
  for node in module.body:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
      definitions[node.name] = node
    elif isinstance(node, (ast.Assign, ast.AnnAssign)):
      targets = node.targets if isinstance(node, ast.Assign) else [node.target]
      for target in targets:
        if isinstance(target, ast.Name):
          definitions[target.id] = node
  return definitions


def _only_binding(module: ast.Module, name: str) -> ast.expr | None:
  """The value of ``name``'s one top-level assignment, or None.

  A second binding would change what the server uses, unseen here.
  """
  bindings = [
    node for node in ast.walk(module)
    if isinstance(node, ast.Name) and node.id == name
    and not isinstance(node.ctx, ast.Load)
  ]
  return next((
    node.value for node in module.body
    if isinstance(node, ast.Assign) and node.targets == bindings
  ), None)


def _registry(module: ast.Module) -> list[tuple[str, str]]:
  registry = _only_binding(module, "_SCHEMA_MIGRATIONS")
  if not isinstance(registry, ast.Tuple):
    fail("_SCHEMA_MIGRATIONS must be bound once, as a literal tuple")

  entries: list[tuple[str, str]] = []
  for item in registry.elts:
    if (
      not isinstance(item, ast.Tuple)
      or len(item.elts) != 2
      or not isinstance(item.elts[0], ast.Constant)
      or not isinstance(item.elts[0].value, str)
      or not isinstance(item.elts[1], ast.Name)
    ):
      fail("each registry entry must be a literal (version, function) pair")
    entries.append((item.elts[0].value, item.elts[1].id))
  return entries


def floor_ids(raw: str, *, source: str) -> frozenset[str]:
  """The literal ``FLOOR_MIGRATIONS`` set of one ``data_floor.py``."""
  try:
    module = ast.parse(raw, filename=source)
  except SyntaxError as exc:
    fail(f"cannot parse {source}: {exc}")
  value = _only_binding(module, "FLOOR_MIGRATIONS")
  if (
    isinstance(value, ast.Call) and len(value.args) == 1 and not value.keywords
    and isinstance(value.func, ast.Name) and value.func.id == "frozenset"
  ):
    try:
      ids = ast.literal_eval(value.args[0])
    except ValueError:
      ids = None
    if isinstance(ids, set) and all(isinstance(v, str) for v in ids):
      return frozenset(ids)
  fail(f"{source} must define FLOOR_MIGRATIONS once, as a literal frozenset of IDs")


def _dependency_nodes(
  definitions: dict[str, ast.AST], root_name: str,
) -> dict[str, ast.AST]:
  dependencies: dict[str, ast.AST] = {}
  pending = [root_name]
  while pending:
    name = pending.pop()
    if name in dependencies:
      continue
    node = definitions.get(name)
    if node is None:
      fail(f"registered migration function {name!r} does not exist")
    dependencies[name] = node
    referenced = {
      child.id for child in ast.walk(node) if isinstance(child, ast.Name)
    }
    pending.extend(sorted(referenced & definitions.keys()))
  return dependencies


def _migration_hash(dependencies: dict[str, ast.AST]) -> str:
  """Fingerprint migration-owned code without freezing runtime modules."""
  shape = "\n".join(
    f"{name}\n{ast.dump(dependencies[name], include_attributes=False)}"
    for name in sorted(dependencies)
  ).encode()
  return hashlib.sha256(shape).hexdigest()


def _app_imports(
  module: ast.Module, dependencies: dict[str, ast.AST],
) -> set[str]:
  """Return runtime ``app`` modules used by one migration dependency set."""
  bound_imports: dict[str, str] = {}
  import_nodes = [
    node for node in module.body
    if isinstance(node, (ast.Import, ast.ImportFrom))
  ]
  for dependency in dependencies.values():
    import_nodes.extend(
      node for node in ast.walk(dependency)
      if isinstance(node, (ast.Import, ast.ImportFrom))
    )
  for node in import_nodes:
    if isinstance(node, ast.ImportFrom) and node.module:
      for alias in node.names:
        target = f"{node.module}.{alias.name}"
        bound_imports[alias.asname or alias.name] = target
    elif isinstance(node, ast.Import):
      for alias in node.names:
        bound_imports[alias.asname or alias.name] = alias.name

  referenced = {
    child.id
    for dependency in dependencies.values()
    for child in ast.walk(dependency)
    if isinstance(child, ast.Name)
  }
  return {
    module_name
    for name, module_name in bound_imports.items()
    if name in referenced
    and (module_name == "app" or module_name.startswith("app."))
  }


def inspect_history(
  raw: str, *, source: str, published: bool = False,
) -> dict[str, tuple[str, str]]:
  """Validate one source revision and return version -> (function, hash).

  Published history is hashed as it is: some entries now at or below the
  floor shipped before migrations had to be self-contained."""
  try:
    module = ast.parse(raw, filename=source)
  except SyntaxError as exc:
    fail(f"cannot parse {source}: {exc}")
  definitions = _definitions(module)
  entries = _registry(module)
  versions = [version for version, _name in entries]
  function_names = [name for _version, name in entries]
  # Registry order owns execution; a shipped full ID is never renumbered
  # merely because another release train used the same numeric prefix.
  if len(versions) != len(set(versions)):
    fail("migration versions must be unique")
  if len(function_names) != len(set(function_names)):
    fail("one migration function cannot own multiple ledger entries")

  history: dict[str, tuple[str, str]] = {}
  for version, function_name in entries:
    dependencies = _dependency_nodes(definitions, function_name)
    runtime_imports = _app_imports(module, dependencies)
    if runtime_imports and not published:
      fail(
        f"new migration {version} depends on mutable runtime module(s): "
        + ", ".join(sorted(runtime_imports))
        + "; keep migration code self-contained"
      )
    history[version] = (function_name, _migration_hash(dependencies))
  return history


def append_only_error(
  published: dict[str, object], candidate: dict[str, object],
  floor: frozenset[str] = frozenset(),
) -> str | None:
  """Explain how candidate rewrites published history, or return ``None``.

  A published entry in ``floor`` (see ``deletable_ids``) may be deleted; every
  other one, and any floor entry still present, is frozen in place.
  """
  published_entries = [
    (version, identity) for version, identity in published.items()
    if version not in floor or version in candidate
  ]
  candidate_entries = list(candidate.items())
  if candidate_entries[:len(published_entries)] == published_entries:
    return None
  for index, (version, identity) in enumerate(published_entries):
    if index >= len(candidate_entries):
      return f"published migration {version} was removed"
    candidate_version, candidate_identity = candidate_entries[index]
    if candidate_version != version:
      return (
        f"published migration {version} was reordered, removed, or renamed "
        f"to {candidate_version}"
      )
    if candidate_identity != identity:
      return f"published migration {version} changed"
  return "published migration history changed"


def floor_error(published: frozenset[str], candidate: frozenset[str]) -> str | None:
  """The floor only grows: an ID leaving it would let older data through."""
  lowered = sorted(published - candidate)
  if lowered:
    return (
      f"FLOOR_MIGRATIONS lost published ID(s) {', '.join(lowered[:3])}; "
      "the floor only grows"
    )
  return None


def deletable_ids(
  published: dict[str, object], published_floor: frozenset[str],
  candidate_floor: frozenset[str],
) -> frozenset[str]:
  """The floor entries the candidate may delete: those published as the floor.

  A release brings the stable branch a raised floor and its deletions at once.
  All of the raised floor may go then too, but only if a database there holds
  every ID of it, so that the candidate refuses none.
  """
  if candidate_floor <= published_floor | published.keys():
    return candidate_floor
  return published_floor


def floor_entry_error(
  published: dict[str, object], candidate: dict[str, object],
  floor: frozenset[str],
) -> str | None:
  """A floor ID is never registered anew: every database already records it."""
  dead = [v for v in candidate if v in floor and v not in published]
  if dead:
    return (
      f"migration {dead[0]} is at the upgrade floor and would never run; "
      "rebase a branch that still has deleted ones, and give new work a new ID"
    )
  return None


def committed_history_error(
  committed: dict[str, str], candidate: dict[str, tuple[str, str]],
) -> str | None:
  """Explain how candidate differs from the checkout's committed ledger."""
  candidate_versions = list(candidate)
  committed_versions = list(committed)
  if candidate_versions != committed_versions:
    return (
      "registry and migration_history.json differ; append the new version and "
      "its hash without editing or renumbering prior entries"
    )
  changed = [
    version for version, (_function, digest) in candidate.items()
    if committed.get(version) != digest
  ]
  if changed:
    return (
      "migration code differs from migration_history.json for "
      + ", ".join(changed)
      + "; restore the matching entry and append a new migration"
    )
  return None


def _committed_history() -> dict[str, str]:
  try:
    committed = json.loads(HISTORY.read_text(encoding="utf-8"))
  except (OSError, json.JSONDecodeError) as exc:
    fail(f"cannot read {HISTORY.relative_to(ROOT)}: {exc}")
  if (
    committed.get("format") != HISTORY_FORMAT
    or committed.get("hash_kind") != HISTORY_HASH_KIND
    or not isinstance(committed.get("migrations"), dict)
  ):
    fail("migration_history.json has an unsupported shape or hash kind")
  migrations = committed["migrations"]
  if not all(
    isinstance(version, str)
    and isinstance(digest, str)
    and len(digest) == 64
    and all(character in "0123456789abcdef" for character in digest)
    for version, digest in migrations.items()
  ):
    fail("migration_history.json contains an invalid migration entry")
  return migrations


def _published_source(ref: str, path: Path, *, required: bool = True) -> str | None:
  try:
    completed = subprocess.run(
      ["git", "show", f"{ref}:{path.as_posix()}"],
      cwd=ROOT,
      text=True,
      capture_output=True,
      check=True,
    )
  except subprocess.CalledProcessError as exc:
    if not required:
      return None
    detail = exc.stderr.strip() or exc.stdout.strip() or "not found"
    fail(f"cannot read published {path.as_posix()} at {ref!r}: {detail}")
  return completed.stdout


def main() -> None:
  parser = argparse.ArgumentParser(
    description="Verify current and already-published schema migration history.",
  )
  parser.add_argument(
    "--against",
    default=os.environ.get("SCHEMA_MIGRATION_BASE_REF"),
    help="Git revision whose migration source is the immutable prefix",
  )
  args = parser.parse_args()

  candidate = inspect_history(
    SOURCE.read_text(encoding="utf-8"), source=str(SOURCE_REPO_PATH),
  )
  checkout_drift = committed_history_error(_committed_history(), candidate)
  if checkout_drift:
    fail(checkout_drift)
  candidate_floor = floor_ids(FLOOR.read_text(encoding="utf-8"), source=str(FLOOR_REPO_PATH))
  if args.against:
    published = inspect_history(
      _published_source(args.against, SOURCE_REPO_PATH),
      source=f"{args.against}:{SOURCE_REPO_PATH}",
      published=True,
    )
    # Releases up to v0.0.4 have no floor of their own.
    raw_floor = _published_source(args.against, FLOOR_REPO_PATH, required=False)
    published_floor = frozenset() if raw_floor is None else floor_ids(
      raw_floor, source=f"{args.against}:{FLOOR_REPO_PATH}",
    )
    if lowered := floor_error(published_floor, candidate_floor):
      fail(lowered)
    if dead := floor_entry_error(published, candidate, candidate_floor):
      fail(dead)
    regression = append_only_error(
      published, candidate, deletable_ids(published, published_floor, candidate_floor),
    )
    if regression:
      fail(regression + "; restore it and append a new migration")
    suffix = f" and {args.against}"
  else:
    suffix = ""
  print(
    f"schema-migrations: {len(candidate)} migration hashes match "
    f"migration_history.json{suffix}"
  )


if __name__ == "__main__":
  main()
