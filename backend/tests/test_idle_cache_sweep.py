import logging
from itertools import count
from types import SimpleNamespace

import pytest

from app import file_cache, idle_cache_sweep
from app.idle_cache_sweep import (
  CANDIDATE_REFRESH_SECONDS,
  DATABASE_IDLE_SECONDS,
  SWEEP_MIN_FILE_BYTES,
  IdleCacheSweeper,
  pass_summary,
  sweep_roots,
)

def _split(file_bytes: int) -> dict:
  return {"available": True, "file_bytes": file_bytes, "anon_bytes": 10, "kernel_bytes": 20}


@pytest.fixture
def pass_environment(tmp_path, monkeypatch):
  """Everything a pass touches outside its own logic, replaced by recorders."""
  tree = tmp_path / "tree"
  tree.mkdir()
  (tree / "big-tool").write_bytes(b"x" * SWEEP_MIN_FILE_BYTES)
  (tree / "nested").mkdir()
  (tree / "nested" / "big-library").write_bytes(b"y" * (SWEEP_MIN_FILE_BYTES + 1))
  (tree / "small-config").write_bytes(b"z" * 100)
  clock = {"now": 1000.0}
  advised: list[list] = []
  database: list[int] = []
  listings: list[int] = []
  real_listing = file_cache.files_at_least

  def listing(paths, min_bytes):
    listings.append(1)
    return real_listing(paths, min_bytes)

  def advise(paths, **_kwargs):
    advised.append(sorted(path.name for path in paths))
    return {"files": len(advised[-1]), "advised_file_bytes": 4096 * len(advised[-1]),
            "skipped_mapped": 0, "errors": 0}

  readings = count(1_000_000, -1000)
  monkeypatch.setattr(idle_cache_sweep, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
  monkeypatch.setattr(idle_cache_sweep, "sweep_roots", lambda _data_dir: (tree,))
  monkeypatch.setattr(idle_cache_sweep, "cgroup_memory_snapshot", lambda: _split(next(readings)))
  monkeypatch.setattr(idle_cache_sweep, "reclaim_database_file_cache",
                      lambda: database.append(1) or {"advised_file_bytes": 777})
  monkeypatch.setattr(idle_cache_sweep, "record_memory_checkpoint_once", lambda *_a, **_k: None)
  monkeypatch.setattr(file_cache, "files_at_least", listing)
  monkeypatch.setattr(file_cache, "reclaim_file_cache", advise)
  monkeypatch.setattr(file_cache, "reclaim_accumulated_cache",
                      lambda _data_dir: {"observed_drop_bytes": 5})
  return SimpleNamespace(
    sweeper=IdleCacheSweeper(tmp_path), clock=clock, advised=advised,
    database=database, listings=listings,
  )


def test_an_idle_pass_advises_large_program_files_only(pass_environment):
  report = pass_environment.sweeper.run(live_chat_ids=())

  assert pass_environment.advised == [["big-library", "big-tool"]]
  assert report["idle"] is True and report["files"] == 2
  assert report["advised_bytes"] == 8192


def test_a_busy_pass_keeps_the_tool_pass_but_leaves_the_instances_files_alone(
  pass_environment, caplog,
):
  with caplog.at_level(logging.INFO, logger="app.idle_cache_sweep"):
    report = pass_environment.sweeper.run(live_chat_ids={"chat-1"})

  assert pass_environment.advised == []
  assert report["idle"] is False and report["busy"] == ["agent turn"]
  assert report["tool_pack_drop_bytes"] == 5
  assert "idle=False busy=agent turn" in caplog.text


def test_every_pass_is_logged_with_the_cgroup_split_before_and_after(
  pass_environment, caplog,
):
  with caplog.at_level(logging.INFO, logger="app.idle_cache_sweep"):
    pass_environment.sweeper.run(live_chat_ids=())

  (line,) = [record.getMessage() for record in caplog.records]
  assert "idle=True" in line
  assert "file=1000000->999000 anon=10->10 kernel=20->20" in line
  assert "files=2 advised_bytes=8192" in line and "duration_ms=" in line


def test_a_pass_under_the_file_cache_floor_does_nothing_and_says_nothing(
  pass_environment, monkeypatch, caplog,
):
  monkeypatch.setattr(file_cache, "reclaim_accumulated_cache", lambda _data_dir: None)

  with caplog.at_level(logging.INFO, logger="app.idle_cache_sweep"):
    assert pass_environment.sweeper.run(live_chat_ids=()) is None

  assert pass_environment.advised == [] and caplog.records == []


def test_the_file_list_is_walked_once_an_hour_not_every_pass(pass_environment):
  clock = pass_environment.clock
  for _ in range(3):
    pass_environment.sweeper.run(live_chat_ids=())
    clock["now"] += 300
  assert pass_environment.listings == [1]

  clock["now"] += CANDIDATE_REFRESH_SECONDS
  pass_environment.sweeper.run(live_chat_ids=())

  assert pass_environment.listings == [1, 1]


def test_the_database_waits_for_a_long_idle_stretch_that_any_busy_pass_restarts(
  pass_environment,
):
  clock, sweeper = pass_environment.clock, pass_environment.sweeper

  def pass_after(seconds, live=()):
    clock["now"] += seconds
    return sweeper.run(live_chat_ids=live)

  assert pass_after(0)["database_advised_bytes"] is None
  assert pass_after(DATABASE_IDLE_SECONDS - 1)["database_advised_bytes"] is None
  assert pass_after(1)["database_advised_bytes"] == 777
  assert pass_after(300, live={"chat-1"})["idle"] is False
  assert pass_after(300)["database_advised_bytes"] is None  # idle stretch restarts here
  assert pass_after(DATABASE_IDLE_SECONDS - 1)["database_advised_bytes"] is None
  assert pass_after(1)["database_advised_bytes"] == 777
  assert len(pass_environment.database) == 2


def test_sweep_roots_cover_the_instances_own_files_but_no_credentials_database_or_image(
  tmp_path,
):
  roots = {str(root) for root in sweep_roots(tmp_path)}

  assert {str(tmp_path / name) for name in ("contrib", "apps", "agent-scratch")} <= roots
  assert {"/tmp", "/var"} <= roots
  untouchable = ("cli-auth", "app-secrets", "db", "run", ".vault", ".secret-key")
  assert not roots & {str(tmp_path / name) for name in untouchable}
  assert not any(root.startswith(("/usr", "/opt", "/app")) for root in roots)


def test_summary_line_reads_in_one_glance():
  report = {
    "idle": False, "busy": ["build", "app job"], "tool_pack_drop_bytes": 0,
    "cgroup_before": _split(300), "cgroup_after": _split(200),
  }

  assert pass_summary(report) == (
    "periodic cache pass: idle=False busy=build+app job file=300->200 "
    "anon=10->10 kernel=20->20 tool_pack_drop=0"
  )


def test_large_files_listing_skips_small_files_and_symlinks(tmp_path):
  (tmp_path / "dir").mkdir()
  big = tmp_path / "dir" / "big"
  big.write_bytes(b"x" * 2048)
  (tmp_path / "small").write_bytes(b"x")
  (tmp_path / "link").symlink_to(big)
  (tmp_path / "linked-dir").symlink_to(tmp_path / "dir", target_is_directory=True)

  assert file_cache.files_at_least([tmp_path, tmp_path / "missing"], 2048) == [big]
