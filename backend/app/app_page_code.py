"""The script an app's parts become, for the shell's own page.

Compiled from the applied source and kept beside it. The file is a cache: Apply
builds it, so a mistake fails there, and reading it builds it again if missing.

Apply also keeps Möbius's own version of each part the app was written against,
so ``app_part_checks`` can tell when an update changed what the app relies on.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app import app_contributions
from app.app_compile_contract import COMPILED_RUNTIME_ARTIFACT_REVISION

log = logging.getLogger(__name__)

_FILE = re.compile(r"([0-9a-f]{40}|[0-9a-f]{64})\.page-(\d+)\.js")


def part_files(contributes: Mapping | None) -> dict[str, str]:
  return {entry["part"]: entry["file"] for entry in (contributes or {}).get("parts", [])}


def original(part: str) -> Path | None:
  """Möbius's own source of a part as it is now, or None when it has none."""
  source = app_contributions.PARTS.get(part)
  path = Path(__file__).resolve().parents[2] / "frontend" / "src" / source if source else None
  return path if path and path.is_file() else None


def original_at_apply(app: Any, part: str) -> Path:
  """Where Apply kept Möbius's own source of that part."""
  from app.applied_app_runtime import runtime_parent

  return runtime_parent(app.id) / "parts" / f"{part}.jsx"


def page_version(app: Any) -> str | None:
  """Names the script the page runs for this app now, or None for none."""
  revision = getattr(app, "runtime_revision", None)
  if not revision or not part_files(app_contributions.active(app)):
    return None
  return f"{revision}.page-{COMPILED_RUNTIME_ARTIFACT_REVISION}"


def _path(app: Any) -> Path | None:
  from app.applied_app_runtime import runtime_parent

  version = page_version(app)
  return runtime_parent(app.id) / f"{version}.js" if version else None


async def compile_staged(contributes: Mapping | None, source_root: Path) -> Path | None:
  """Compile the parts in ``source_root``; None when it has none."""
  from app.compiler import compile_page_parts
  from app.config import get_settings

  files = part_files(contributes)
  if not files:
    return None
  parent = Path(get_settings().data_dir) / "app-runtime"
  parent.mkdir(parents=True, exist_ok=True)
  handle, name = tempfile.mkstemp(prefix=".page-", suffix=".js", dir=parent)
  os.close(handle)
  staged = Path(name)
  try:
    await compile_page_parts(files, out_path=staged, source_root=source_root)
  except BaseException:
    staged.unlink(missing_ok=True)
    raise
  return staged


def publish(app: Any, staged: Path) -> Path | None:
  """Move a compiled script beside the applied revision it was built from."""
  target = _path(app)
  if target is None:
    staged.unlink(missing_ok=True)
    return None
  staged.replace(target)
  return target


def keep_originals(app: Any) -> None:
  """Note the version of Möbius's parts the applied app now stands on. The app
  is live by then, so a note that cannot be written only means no check."""
  # The app validator reads this module without the server's packages.
  from app.storage_io import atomic_write

  try:
    for part in part_files(app_contributions.active(app)):
      if source := original(part):
        kept = original_at_apply(app, part)
        kept.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(kept, source.read_text(encoding="utf-8"))
  except OSError:
    log.warning("Could not keep the parts app %s was written against", app.id, exc_info=True)


async def ensure_bundle(app: Any) -> Path | None:
  """This app's current page script, compiled if the file is missing."""
  from app.applied_app_runtime import runtime_root

  target = _path(app)
  if target is None or target.is_file():
    return target
  staged = await compile_staged(app_contributions.active(app), runtime_root(app))
  staged.replace(target)
  return target


def prune(parent: Path, keep_revisions: set[str]) -> None:
  """Remove scripts of revisions or compiler versions no longer in use."""
  for path in parent.iterdir():
    match = _FILE.fullmatch(path.name)
    if match and (
      match[1] not in keep_revisions
      or int(match[2]) != COMPILED_RUNTIME_ARTIFACT_REVISION
    ):
      path.unlink(missing_ok=True)
