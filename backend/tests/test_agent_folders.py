"""Measuring and deleting folders an agent could write to (``app.agent_folders``)."""

import os
import stat

import pytest

from app import agent_folders

MIB = 1024 * 1024


def _file(path, mib=1):
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_bytes(os.urandom(mib * MIB))
  return path


def _nested(folder, depth):
  """``depth`` folders inside each other, made without the long path."""
  current = os.open(folder, os.O_RDONLY)
  for _ in range(depth):
    os.mkdir("d", dir_fd=current)
    inner = os.open("d", os.O_RDONLY, dir_fd=current)
    os.close(current)
    current = inner
  os.close(current)


@pytest.mark.parametrize("mode", [0o000, 0o333, 0o444, 0o555])
def test_a_folder_without_permissions_is_counted_and_deleted_all_the_same(tmp_path, mode):
  root = tmp_path / "copy"
  _file(root / "pkg/mod/one")
  os.chmod(root / "pkg/mod", mode)
  os.chmod(root / "pkg", mode)
  assert MIB <= agent_folders.disk_bytes(root) < 2 * MIB
  assert agent_folders.remove(root) >= MIB
  assert not root.exists()


def test_deleting_works_without_measuring_first(tmp_path):
  root = tmp_path / "copy"
  _file(root / "pkg/one")
  os.chmod(root / "pkg", 0o000)
  os.chmod(root, 0o555)
  agent_folders.remove(root)
  assert not root.exists()


def test_a_link_is_neither_followed_nor_changed(tmp_path):
  outside = tmp_path / "outside"
  _file(outside / "kept")
  os.chmod(outside, 0o555)
  root = tmp_path / "copy"
  root.mkdir()
  (root / "link").symlink_to(outside)
  assert agent_folders.disk_bytes(root) < MIB
  agent_folders.remove(root)
  assert not root.exists() and (outside / "kept").exists()
  assert stat.S_IMODE(outside.stat().st_mode) == 0o555
  (tmp_path / "whole").symlink_to(outside)
  assert agent_folders.disk_bytes(tmp_path / "whole") == 0
  with pytest.raises(NotADirectoryError):
    agent_folders.remove(tmp_path / "whole")
  assert (outside / "kept").exists()
  os.chmod(outside, 0o755)  # so the test's own folder can be deleted


def test_a_hard_linked_file_counts_once_across_a_chats_folders(tmp_path):
  one, other = tmp_path / "copy", tmp_path / "home"
  _file(one / "store/a", 4)
  other.mkdir()
  os.link(one / "store/a", one / "b")
  os.link(one / "store/a", other / "c")
  assert 4 * MIB <= agent_folders.disk_bytes(one, other) < 5 * MIB
  agent_folders.remove(one)
  assert 4 * MIB <= agent_folders.disk_bytes(other) < 5 * MIB


def test_folders_nested_too_deep_cannot_be_counted_but_are_deleted(tmp_path):
  root = tmp_path / "copy"
  root.mkdir()
  _nested(root, 3000)  # deeper than Python recurses, a path can say, or a process may hold open
  assert agent_folders.disk_bytes(root) is None
  agent_folders.remove(root)
  assert not root.exists()


def test_counting_a_missing_folder_is_nothing_and_deleting_it_is_done(tmp_path):
  assert agent_folders.disk_bytes(tmp_path / "none") == 0
  assert agent_folders.remove(tmp_path / "none") == 0


def test_no_handles_are_left_open(tmp_path):
  root = tmp_path / "copy"
  root.mkdir()
  _nested(root, 200)
  before = len(os.listdir("/proc/self/fd"))
  agent_folders.disk_bytes(root)
  agent_folders.remove(root)
  assert len(os.listdir("/proc/self/fd")) == before


def test_what_cannot_be_deleted_is_said(tmp_path, monkeypatch, caplog):
  root = tmp_path / "copy"
  _file(root / "a")

  def refuse(*_args, **_kwargs):
    raise PermissionError("no")

  monkeypatch.setattr(agent_folders.os, "unlink", refuse)
  assert agent_folders.try_remove(root) == 0
  assert "could not delete all of" in caplog.text
  with pytest.raises(PermissionError):
    agent_folders.remove(root)
