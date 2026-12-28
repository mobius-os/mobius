import mmap
import os

import pytest

from app import file_cache


def test_reclaim_file_cache_skips_mapped_files(tmp_path, monkeypatch):
  mapped_path = tmp_path / "mapped.bin"
  idle_path = tmp_path / "idle.bin"
  mapped_path.write_bytes(b"m" * 4096)
  idle_path.write_bytes(b"i" * 4096)
  calls = []
  monkeypatch.setattr(os, "posix_fadvise", lambda fd, offset, length, advice: calls.append(os.fstat(fd).st_ino))

  with mapped_path.open("r+b") as handle, mmap.mmap(handle.fileno(), 0):
    result = file_cache.reclaim_file_cache([tmp_path])

  assert result["files"] == 1
  assert result["skipped_mapped"] == 1
  assert calls == [idle_path.stat().st_ino]


def test_reclaim_file_cache_can_advise_mapped_provider_file(tmp_path, monkeypatch):
  mapped_path = tmp_path / "provider.bin"
  mapped_path.write_bytes(b"p" * 4096)
  calls = []
  monkeypatch.setattr(
    os,
    "posix_fadvise",
    lambda fd, offset, length, advice: calls.append(os.fstat(fd).st_ino),
  )

  with mapped_path.open("r+b") as handle, mmap.mmap(handle.fileno(), 0):
    result = file_cache.reclaim_file_cache(
      [mapped_path], skip_mapped=False,
    )

  assert result["files"] == 1
  assert result["skipped_mapped"] == 0
  assert calls == [mapped_path.stat().st_ino]


def test_provider_tool_paths_rejects_unknown_provider():
  assert file_cache.provider_tool_paths("other") == ()


def test_settled_turn_paths_excludes_owner_data_and_credentials(tmp_path):
  for repo in ("platform", "contrib/candidate", "worktrees/candidate", "apps/example"):
    (tmp_path / repo / ".git" / "objects" / "pack").mkdir(parents=True)
  paths = file_cache.settled_turn_paths(tmp_path, "chat-1")

  assert set(paths) == {
    tmp_path / "agent-browser-profiles" / "chat-chat-1",
    *(tmp_path / repo / ".git" / "objects" / "pack" for repo in (
      "platform", "contrib/candidate", "worktrees/candidate", "apps/example",
    )),
  }
  assert all("cli-auth" not in str(path) for path in paths)
  assert all(str(tmp_path / "db") not in str(path) for path in paths)


def test_settled_cleanup_advises_git_packs_without_walking_checkout_source(
  tmp_path, monkeypatch,
):
  """A per-turn walk of every checkout cost seconds of server CPU per turn."""
  pack = tmp_path / "platform" / ".git" / "objects" / "pack" / "pack-1.pack"
  pack.parent.mkdir(parents=True)
  pack.write_bytes(b"p" * 4096)
  for source in ("platform/backend/app.py", "platform/.git/objects/ab/cdef",
                 "contrib/review/worktree/frontend/src/App.jsx"):
    (tmp_path / source).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / source).write_bytes(b"s" * 4096)
  advised = []
  monkeypatch.setattr(
    os, "posix_fadvise", lambda fd, *args: advised.append(os.fstat(fd).st_ino),
  )
  file_cache.reclaim_file_cache(file_cache.settled_turn_paths(tmp_path, "chat"))
  assert advised == [pack.stat().st_ino]


def test_advised_size_is_not_reported_as_reclaimed_memory(tmp_path, monkeypatch):
  path = tmp_path / 'cold.bin'
  path.write_bytes(b'x' * 8192)
  samples = iter([100, 120])  # Concurrent work can increase cache during cleanup.
  monkeypatch.setattr(file_cache, 'cached_file_bytes', lambda: next(samples))
  monkeypatch.setattr(os, 'posix_fadvise', lambda *args: None)
  result = file_cache.reclaim_file_cache([path])
  assert result['advised_file_bytes'] == 8192
  assert 'bytes' not in result
  assert result['file_cache_before_bytes'] == 100
  assert result['file_cache_after_bytes'] == 120


def test_duplicate_files_are_advised_once_and_symlinks_are_not_followed(tmp_path, monkeypatch):
  source = tmp_path / 'source'
  source.mkdir()
  path = source / 'tool'
  path.write_bytes(b'x' * 4096)
  os.link(path, source / 'hardlink')
  (source / 'symlink').symlink_to(path)
  (tmp_path / 'linked-root').symlink_to(source, target_is_directory=True)
  calls = []
  monkeypatch.setattr(os, 'posix_fadvise', lambda *args: calls.append(args))
  result = file_cache.reclaim_file_cache([source, path, tmp_path / 'linked-root'])
  assert len(calls) == result['files'] == 1
  assert result['errors'] == 0


def test_file_replaced_before_open_is_not_advised(tmp_path, monkeypatch):
  path = tmp_path / 'file'
  path.write_bytes(b'x' * 4096)
  replacement = tmp_path / 'replacement'
  replacement.write_bytes(b'y' * 4096)
  real_open = os.open
  calls = []
  def replace_before_open(candidate, flags):
    replacement.replace(path)
    return real_open(candidate, flags)
  monkeypatch.setattr(os, 'open', replace_before_open)
  monkeypatch.setattr(os, 'posix_fadvise', lambda *args: calls.append(args))
  assert file_cache.reclaim_file_cache([path])['files'] == 0
  assert calls == []


def test_missing_root_and_unsupported_advice_are_optional(tmp_path, monkeypatch):
  assert file_cache.reclaim_file_cache([tmp_path / 'missing'])['files'] == 0
  monkeypatch.delattr(os, 'posix_fadvise')
  assert file_cache.reclaim_file_cache([tmp_path])['supported'] is False


def test_settled_cleanup_separates_tool_and_source_mapping_policy(tmp_path, monkeypatch):
  calls = []
  monkeypatch.setattr(file_cache, 'settled_tool_paths', lambda: ('tool',))
  monkeypatch.setattr(file_cache, 'settled_turn_paths', lambda *args: ('source',))
  monkeypatch.setattr(file_cache, 'reclaim_file_cache', lambda paths, **kw: calls.append((paths, kw)))
  file_cache.reclaim_settled_cache(tmp_path, 'chat')
  assert calls == [(('tool',), {'skip_mapped': False}), (('source',), {})]


def test_provider_cleanup_runs_off_event_loop_and_failure_does_not_escape(monkeypatch):
  import asyncio
  import threading
  loop_thread = threading.get_ident()
  threads = []
  monkeypatch.setattr(file_cache, 'provider_tool_paths', lambda p: ('tool',))
  def cleanup(paths, **kwargs):
    threads.append(threading.get_ident())
    assert kwargs == {'skip_mapped': False}
    raise OSError('optional advice unavailable')
  monkeypatch.setattr(file_cache, 'reclaim_file_cache', cleanup)
  asyncio.run(file_cache.reclaim_provider_cache('codex'))
  assert len(threads) == 1
  assert threads[0] != loop_thread


def test_build_cleanup_follows_owned_dependency_symlink(tmp_path, monkeypatch):
  frontend = tmp_path / 'frontend'
  baked = tmp_path / 'baked-dependencies'
  frontend.mkdir()
  baked.mkdir()
  dependency = baked / 'compiler.js'
  dependency.write_bytes(b'x' * 4096)
  (frontend / 'node_modules').symlink_to(baked, target_is_directory=True)
  monkeypatch.setattr(file_cache.shutil, 'which', lambda _: None)
  advised = []
  monkeypatch.setattr(os, 'posix_fadvise', lambda fd, *args: advised.append(os.fstat(fd).st_ino))
  result = file_cache.reclaim_file_cache(file_cache.frontend_tool_paths(frontend))
  assert advised == [dependency.stat().st_ino]
  assert result['files'] == 1


def test_symlinked_directory_is_not_traversed(tmp_path, monkeypatch):
  source = tmp_path / 'source'
  outside = tmp_path / 'outside'
  source.mkdir()
  outside.mkdir()
  (outside / 'file').write_bytes(b'x' * 4096)
  (source / 'linked').symlink_to(outside, target_is_directory=True)
  calls = []
  monkeypatch.setattr(os, 'posix_fadvise', lambda *args: calls.append(args))
  assert file_cache.reclaim_file_cache([source])['files'] == 0
  assert calls == []


def test_background_work_cleanup_covers_every_repository_pack_but_no_chat_profile(
  tmp_path, monkeypatch,
):
  """Scheduled jobs and boot read the same packs a turn does, with no chat."""
  for repo in ("platform", "contrib/candidate", "worktrees/candidate", "apps/example"):
    (tmp_path / repo / ".git" / "objects" / "pack").mkdir(parents=True)
  (tmp_path / "agent-browser-profiles" / "chat-any").mkdir(parents=True)
  calls = []
  monkeypatch.setattr(file_cache, "settled_tool_paths", lambda: ("tool",))
  monkeypatch.setattr(
    file_cache, "reclaim_file_cache",
    lambda paths, **kw: calls.append((tuple(paths), kw)),
  )

  file_cache.reclaim_background_work_cache(tmp_path)

  assert calls[0] == (("tool",), {"skip_mapped": False})
  source_paths, source_policy = calls[1]
  assert source_policy == {}
  assert set(source_paths) == {
    tmp_path / repo / ".git" / "objects" / "pack" for repo in (
      "platform", "contrib/candidate", "worktrees/candidate", "apps/example",
    )
  }
  assert all("agent-browser-profiles" not in str(path) for path in source_paths)


@pytest.mark.parametrize("cached", [None, file_cache.ACCUMULATED_CACHE_FLOOR_BYTES - 1])
def test_periodic_release_waits_for_the_floor(tmp_path, monkeypatch, cached):
  """A quiet instance, or one without a readable cgroup, is left alone."""
  calls = []
  monkeypatch.setattr(file_cache, "cached_file_bytes", lambda: cached)
  monkeypatch.setattr(file_cache, "reclaim_background_work_cache", calls.append)

  assert file_cache.reclaim_accumulated_cache(tmp_path) is None
  assert calls == []


def _readings(*values):
  """Successive cgroup readings, as a pass taken before and after sees them."""
  readings = iter(values)
  return lambda: next(readings)


def test_periodic_release_frees_what_a_long_turn_keeps_hot(tmp_path, monkeypatch):
  """Over the floor, the tick reuses the background-work cleanup unchanged and
  reports what the container's file cache did, so the caller can log it."""
  calls = []
  floor = file_cache.ACCUMULATED_CACHE_FLOOR_BYTES
  monkeypatch.setattr(
    file_cache, "cached_file_bytes", _readings(floor, floor - 50 * 1024 * 1024),
  )
  monkeypatch.setattr(file_cache, "reclaim_background_work_cache", calls.append)

  advice = file_cache.reclaim_accumulated_cache(tmp_path)

  assert calls == [tmp_path]
  assert advice["file_cache_before_bytes"] == floor
  assert advice["file_cache_after_bytes"] == floor - 50 * 1024 * 1024
  assert advice["observed_drop_bytes"] == 50 * 1024 * 1024


def test_periodic_release_claims_no_drop_when_the_counter_only_grew(
  tmp_path, monkeypatch,
):
  """A pass that races a busy turn can end with more cache than it started
  with. Reporting that as a release would make a useless pass look productive,
  so the drop floors at zero and the caller stays quiet."""
  floor = file_cache.ACCUMULATED_CACHE_FLOOR_BYTES
  monkeypatch.setattr(
    file_cache, "cached_file_bytes", _readings(floor, floor + 10 * 1024 * 1024),
  )
  monkeypatch.setattr(file_cache, "reclaim_background_work_cache", lambda _path: None)

  assert file_cache.reclaim_accumulated_cache(tmp_path)["observed_drop_bytes"] == 0


def test_resident_bytes_counts_the_pages_a_freshly_written_file_holds(tmp_path):
  whole_pages = tmp_path / "whole.bin"
  whole_pages.write_bytes(b"x" * (3 * mmap.PAGESIZE))
  partial_page = tmp_path / "partial.bin"
  partial_page.write_bytes(b"x" * (mmap.PAGESIZE + 10))

  assert file_cache.resident_bytes(whole_pages) == 3 * mmap.PAGESIZE
  assert file_cache.resident_bytes(partial_page) == mmap.PAGESIZE + 10  # never past the file


def test_resident_bytes_is_zero_for_an_empty_file_and_unknown_for_anything_else(tmp_path):
  empty = tmp_path / "empty.bin"
  empty.write_bytes(b"")
  link = tmp_path / "link.bin"
  link.symlink_to(empty)

  assert file_cache.resident_bytes(empty) == 0
  assert file_cache.resident_bytes(tmp_path / "missing.bin") is None
  assert file_cache.resident_bytes(link) is None
  assert file_cache.resident_bytes(tmp_path) is None


def test_frontend_tool_cleanup_lists_the_large_files_once_per_install(
  tmp_path, monkeypatch,
):
  large = b"x" * file_cache.WORTH_ADVISING_BYTES
  frontend, baked, node = tmp_path / "frontend", tmp_path / "baked", tmp_path / "node"
  frontend.mkdir()
  baked.mkdir()
  (frontend / "node_modules").symlink_to(baked, target_is_directory=True)
  (baked / "small.js").write_bytes(b"x")
  (baked / "bundle.js").write_bytes(large)
  node.write_bytes(large)
  monkeypatch.setattr(file_cache.shutil, "which", lambda _name: str(node))
  advised, walks = [], []
  monkeypatch.setattr(file_cache, "reclaim_file_cache", lambda paths: advised.append(set(paths)))
  walk = file_cache.files_at_least
  monkeypatch.setattr(
    file_cache, "files_at_least", lambda *args: walks.append(args) or walk(*args),
  )

  file_cache.reclaim_frontend_tool_cache(frontend)
  file_cache.reclaim_frontend_tool_cache(frontend)
  assert advised == [{baked / "bundle.js", node}] * 2
  assert len(walks) == 1

  (baked / "added.js").write_bytes(large)
  (baked / ".package-lock.json").write_text("{}")
  file_cache.reclaim_frontend_tool_cache(frontend)
  assert advised[-1] == {baked / "bundle.js", baked / "added.js", node}
