"""Keep the editable frontend from carrying a second copy of the image's packages.

A fresh volume links ``frontend/node_modules`` to the image's installed tree.
A dependency-changing update detaches that link and runs ``npm ci`` into a real
directory (about 0.5 GB of the data volume). When a later image or update
brings the lock back to the image's own, nothing relinks it, so the copy stays
forever. This module swaps such a copy back for the link, only when the lock
inputs and npm's installed-tree record both match the image byte for byte, which
means ``npm ci`` would produce exactly the tree the link points at.
"""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

_LOCK_INPUTS = ("package.json", "package-lock.json")
# npm's record of the installed tree; it is written last, so a partial or
# interrupted install lacks it.
_INSTALLED_RECORD = ".package-lock.json"
_RETIRED_PREFIX = ".node_modules.retired-"


def _same_bytes(first: Path, second: Path) -> bool:
  try:
    return first.read_bytes() == second.read_bytes()
  except OSError:
    return False


def _matches_image(frontend_dir: Path, baked_dir: Path) -> bool:
  baked_modules = baked_dir / "node_modules"
  modules = frontend_dir / "node_modules"
  return (
    baked_modules.is_dir()
    and all(_same_bytes(frontend_dir / name, baked_dir / name) for name in _LOCK_INPUTS)
    and _same_bytes(modules / _INSTALLED_RECORD, baked_modules / _INSTALLED_RECORD)
  )


def reattach_baked_node_modules(frontend_dir: Path, baked_dir: Path) -> Path | None:
  """Replace a redundant real ``node_modules`` with the link to the image's.

  Returns the directory it moved aside, for the caller to delete off the
  critical path, or ``None`` when nothing changed. Call it while nothing builds
  or installs (startup, or under the build lease). Any doubt leaves the copy.
  """
  modules = frontend_dir / "node_modules"
  if modules.is_symlink() or not modules.is_dir():
    return None
  if not _matches_image(frontend_dir, baked_dir):
    return None
  retired = frontend_dir / f"{_RETIRED_PREFIX}{uuid.uuid4().hex}"
  os.rename(modules, retired)
  try:
    modules.symlink_to(baked_dir / "node_modules", target_is_directory=True)
  except OSError:
    os.rename(retired, modules)
    raise
  return retired


def retired_node_modules(frontend_dir: Path) -> list[Path]:
  """Moved-aside copies, including ones an interrupted deletion left behind."""
  if not frontend_dir.is_dir():
    return []
  return sorted(frontend_dir.glob(f"{_RETIRED_PREFIX}*"))


def delete_retired_node_modules(frontend_dir: Path) -> int:
  """Delete every moved-aside copy; returns how many were removed."""
  removed = 0
  for path in retired_node_modules(frontend_dir):
    shutil.rmtree(path, ignore_errors=True)
    removed += int(not path.exists())
  return removed
