"""A detached node_modules copy is swapped back for the image's link only when
npm ci would reproduce the image's tree byte for byte."""

import asyncio
import logging
from pathlib import Path

import pytest

from app import frontend_dependencies as deps
from app import runtime_supervisors


def _tree(root: Path, *, lock: str = "lock-v1", installed: str = "installed-v1") -> Path:
  """A frontend directory (or the image's copy of one) with an installed tree."""
  (root / "node_modules" / "left-pad").mkdir(parents=True)
  (root / "node_modules" / "left-pad" / "index.js").write_text("module.exports = 1;")
  (root / "node_modules" / ".package-lock.json").write_text(installed)
  (root / "package.json").write_text('{"name": "shell"}')
  (root / "package-lock.json").write_text(lock)
  return root


@pytest.fixture
def frontend(tmp_path):
  baked = _tree(tmp_path / "baked")
  return _tree(tmp_path / "data-frontend"), baked


def test_a_redundant_node_modules_copy_is_replaced_by_the_image_link(frontend):
  data, baked = frontend

  retired = deps.reattach_baked_node_modules(data, baked)

  modules = data / "node_modules"
  assert modules.is_symlink()
  assert modules.resolve() == (baked / "node_modules").resolve()
  assert (modules / "left-pad" / "index.js").read_text() == "module.exports = 1;"
  # The copy is moved aside, not deleted inline: deleting takes seconds.
  assert retired is not None and (retired / "left-pad" / "index.js").is_file()
  assert deps.retired_node_modules(data) == [retired]
  assert deps.delete_retired_node_modules(data) == 1
  assert deps.retired_node_modules(data) == []


@pytest.mark.parametrize("changed", ["package.json", "package-lock.json", "installed"])
def test_a_copy_that_could_differ_from_the_image_is_left_alone(frontend, changed):
  data, baked = frontend
  target = (
    data / "node_modules" / ".package-lock.json" if changed == "installed"
    else data / changed
  )
  target.write_text("edited locally")

  assert deps.reattach_baked_node_modules(data, baked) is None

  assert not (data / "node_modules").is_symlink()
  assert deps.retired_node_modules(data) == []


def test_an_interrupted_install_without_npms_record_is_left_alone(frontend):
  data, baked = frontend
  (data / "node_modules" / ".package-lock.json").unlink()

  assert deps.reattach_baked_node_modules(data, baked) is None
  assert (data / "node_modules" / "left-pad").is_dir()


def test_an_existing_link_or_a_missing_directory_is_a_no_op(tmp_path, frontend):
  data, baked = frontend
  assert deps.reattach_baked_node_modules(data, baked) is not None
  assert deps.reattach_baked_node_modules(data, baked) is None  # already linked

  empty = tmp_path / "no-modules"
  empty.mkdir()
  assert deps.reattach_baked_node_modules(empty, baked) is None


def test_a_failed_link_puts_the_copy_back(frontend, monkeypatch):
  data, baked = frontend

  def refuse(*_args, **_kwargs):
    raise OSError("read-only filesystem")

  monkeypatch.setattr(Path, "symlink_to", refuse)
  with pytest.raises(OSError):
    deps.reattach_baked_node_modules(data, baked)

  assert (data / "node_modules" / "left-pad" / "index.js").is_file()
  assert not (data / "node_modules").is_symlink()
  assert deps.retired_node_modules(data) == []


class _Settings:
  data_dir = "/tmp"


def _supervisors():
  return runtime_supervisors.RuntimeSupervisors(
    settings=_Settings(), logger=logging.getLogger("test"),
    restart_authorization=None, restart_fallback_chats=[],
  )


@pytest.mark.asyncio
async def test_boot_relinks_then_deletes_the_copy_in_the_background(
  frontend, monkeypatch,
):
  data, baked = frontend
  monkeypatch.delenv("MOBIUS_TEST_RUNTIME", raising=False)
  monkeypatch.setattr("app.frontend_watcher._FRONTEND_DIR", data)
  monkeypatch.setattr(
    "app.platform_update.BAKED_FRONTEND_NODE_MODULES", baked / "node_modules",
  )
  supervisors = _supervisors()

  await supervisors._release_redundant_frontend_dependencies()
  assert (data / "node_modules").is_symlink()
  await asyncio.gather(*supervisors._tasks.values())

  assert deps.retired_node_modules(data) == []


@pytest.mark.asyncio
async def test_boot_collects_a_copy_an_interrupted_deletion_left_behind(
  frontend, monkeypatch,
):
  data, baked = frontend
  assert deps.reattach_baked_node_modules(data, baked) is not None  # now a link
  monkeypatch.delenv("MOBIUS_TEST_RUNTIME", raising=False)
  monkeypatch.setattr("app.frontend_watcher._FRONTEND_DIR", data)
  monkeypatch.setattr(
    "app.platform_update.BAKED_FRONTEND_NODE_MODULES", baked / "node_modules",
  )
  supervisors = _supervisors()

  await supervisors._release_redundant_frontend_dependencies()
  await asyncio.gather(*supervisors._tasks.values())

  assert deps.retired_node_modules(data) == []


@pytest.mark.asyncio
async def test_a_running_build_defers_the_swap_to_the_next_boot(frontend, monkeypatch):
  from app.build_admission import BuildLeaseUnavailable

  data, baked = frontend
  monkeypatch.delenv("MOBIUS_TEST_RUNTIME", raising=False)
  monkeypatch.setattr("app.frontend_watcher._FRONTEND_DIR", data)
  monkeypatch.setattr(
    "app.platform_update.BAKED_FRONTEND_NODE_MODULES", baked / "node_modules",
  )

  def busy(**_kwargs):
    raise BuildLeaseUnavailable("another JS build holds the lease")

  monkeypatch.setattr("app.build_admission.build_lease", busy)
  supervisors = _supervisors()

  await supervisors._release_redundant_frontend_dependencies()

  assert not (data / "node_modules").is_symlink()
  assert supervisors._tasks == {}
