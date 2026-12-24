import logging
import sysconfig
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import file_cache, idle_cache_sweep
from app.idle_cache_sweep import (
  BUSY_BULGE_BYTES,
  CANDIDATE_REFRESH_SECONDS,
  DATABASE_IDLE_SECONDS,
  DATABASE_RESIDENT_BUDGET_BYTES,
  SWEEP_MIN_FILE_BYTES,
  IdleCacheSweeper,
  pass_summary,
  sweep_roots,
)

def _split(file_bytes: int) -> dict:
  return {"available": True, "file_bytes": file_bytes, "anon_bytes": 10, "kernel_bytes": 20}


def _big_file(directory, name, extra=0):
  directory.mkdir(parents=True, exist_ok=True)
  (directory / name).write_bytes(b"x" * (SWEEP_MIN_FILE_BYTES + extra))


@pytest.fixture
def pass_environment(tmp_path, monkeypatch):
  """Everything a pass touches outside its own logic, replaced by recorders."""
  trees = {name: tmp_path / name for name in ("cold", "programs", "working")}
  _big_file(trees["cold"], "session-transcript")
  _big_file(trees["programs"], "native-library")
  _big_file(trees["working"], "big-tool")
  _big_file(trees["working"] / "nested", "big-library", extra=1)
  (trees["working"] / "small-config").write_bytes(b"z" * 100)
  clock = {"now": 1000.0}
  advised: list[tuple[list[str], bool]] = []
  database: list[int] = []
  database_cached = {"bytes": 0}
  file_cache_size = {"bytes": BUSY_BULGE_BYTES // 2}
  listings: list[int] = []
  cache_after = {"bytes": BUSY_BULGE_BYTES // 2}

  def listing(groups, min_bytes):
    listings.append(1)
    return {name: file_cache.files_at_least(roots, min_bytes) for name, roots in groups.items()}

  def advise(paths, *, skip_mapped=True):
    advised.append((sorted(path.name for path in paths), skip_mapped))
    return {"files": len(advised[-1][0]), "advised_file_bytes": 4096 * len(advised[-1][0]),
            "skipped_mapped": 0, "errors": 0}

  readings = count(1_000_000, -1000)
  monkeypatch.setattr(idle_cache_sweep, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
  monkeypatch.setattr(idle_cache_sweep, "sweep_roots",
                      lambda _data_dir: {name: (tree,) for name, tree in trees.items()})
  monkeypatch.setattr(idle_cache_sweep, "cgroup_memory_snapshot", lambda: _split(next(readings)))
  monkeypatch.setattr(idle_cache_sweep, "reclaim_database_file_cache",
                      lambda: database.append(1) or {"advised_file_bytes": 777})
  monkeypatch.setattr(idle_cache_sweep, "database_file_cache_bytes",
                      lambda: database_cached["bytes"])
  monkeypatch.setattr(idle_cache_sweep, "record_memory_checkpoint_once", lambda *_a, **_k: None)
  monkeypatch.setattr(file_cache, "files_at_least_in_child", listing)
  monkeypatch.setattr(file_cache, "cached_file_bytes", lambda: cache_after["bytes"])
  monkeypatch.setattr(file_cache, "reclaim_file_cache", advise)
  monkeypatch.setattr(file_cache, "reclaim_accumulated_cache",
                      lambda _data_dir: {"observed_drop_bytes": 5,
                                         "file_cache_before_bytes": file_cache_size["bytes"]})
  return SimpleNamespace(
    sweeper=IdleCacheSweeper(tmp_path), clock=clock, advised=advised,
    database=database, database_cached=database_cached, listings=listings,
    file_cache_size=file_cache_size, cache_after=cache_after,
  )


def test_an_idle_pass_advises_cold_data_programs_and_working_files(pass_environment):
  report = pass_environment.sweeper.run(live_chat_ids=())

  assert pass_environment.advised == [
    (["session-transcript"], True),
    (["native-library"], False),
    (["big-library", "big-tool"], True),
  ]
  assert report["idle"] is True and report["files"] == 4
  assert report["advised_bytes"] == 4 * 4096


def test_a_busy_pass_releases_cold_data_and_programs_but_leaves_working_files_alone(
  pass_environment, caplog,
):
  with caplog.at_level(logging.INFO, logger="app.idle_cache_sweep"):
    report = pass_environment.sweeper.run(live_chat_ids={"chat-1"})

  assert pass_environment.advised == [
    (["session-transcript"], True),
    (["native-library"], False),
  ]
  assert report["idle"] is False and report["busy"] == ["agent turn"]
  assert report["tool_pack_drop_bytes"] == 5 and report["files"] == 2
  assert "idle=False busy=agent turn" in caplog.text


def test_a_busy_pass_also_releases_working_files_once_the_cache_has_bulged(pass_environment):
  size = pass_environment.file_cache_size

  size["bytes"] = BUSY_BULGE_BYTES
  assert pass_environment.sweeper.run(live_chat_ids={"chat-1"})["working_swept"] is False

  size["bytes"] = BUSY_BULGE_BYTES + 1
  report = pass_environment.sweeper.run(live_chat_ids={"chat-1"})

  assert report["idle"] is False and report["working_swept"] is True
  assert pass_environment.advised[-1] == (["big-library", "big-tool"], True)


def test_the_python_install_is_advised_even_when_a_live_process_maps_it(pass_environment):
  pass_environment.sweeper.run(live_chat_ids={"chat-1"})

  skip_mapped = {names[0]: flag for names, flag in pass_environment.advised}
  assert skip_mapped == {"session-transcript": True, "native-library": False}


def test_every_pass_is_logged_with_the_cgroup_split_before_and_after(
  pass_environment, caplog,
):
  with caplog.at_level(logging.INFO, logger="app.idle_cache_sweep"):
    pass_environment.sweeper.run(live_chat_ids=())

  (line,) = [record.getMessage() for record in caplog.records]
  assert "idle=True" in line
  assert "file=1000000->999000 anon=10->10 kernel=20->20" in line
  assert "working_swept=True files=4 advised_bytes=16384 skipped_mapped=0 errors=0 candidates=4" in line
  assert "database_cached_bytes=0 database_advised_bytes=None duration_ms=" in line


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
  assert len(pass_environment.listings) == 1

  clock["now"] += CANDIDATE_REFRESH_SECONDS
  pass_environment.sweeper.run(live_chat_ids=())

  assert len(pass_environment.listings) == 2


def test_the_file_list_is_rebuilt_early_when_new_files_may_be_holding_the_cache(
  pass_environment,
):
  sweeper, size = pass_environment.sweeper, pass_environment.file_cache_size
  walks = lambda: len(pass_environment.listings)  # noqa: E731

  sweeper.run(live_chat_ids=())
  sweeper.run(live_chat_ids=())
  assert walks() == 1

  sweeper.run(live_chat_ids={"chat-1"})   # busy, cache ordinary: nothing new to find yet
  assert walks() == 1
  sweeper.run(live_chat_ids=())           # first idle pass after busy: files made meanwhile
  assert walks() == 2
  sweeper.run(live_chat_ids=())
  assert walks() == 2

  size["bytes"] = BUSY_BULGE_BYTES + 1    # each new bulge is rebuilt, busy or not
  sweeper.run(live_chat_ids={"chat-1"})
  sweeper.run(live_chat_ids={"chat-1"})
  assert walks() == 4


def test_a_cache_the_pass_cannot_shrink_is_not_walked_again_until_it_grows(pass_environment):
  sweeper = pass_environment.sweeper
  size, after = pass_environment.file_cache_size, pass_environment.cache_after
  walks = lambda: len(pass_environment.listings)  # noqa: E731

  def busy_pass(before, remaining):
    size["bytes"], after["bytes"] = before, remaining
    return sweeper.run(live_chat_ids={"chat-1"})["working_swept"]

  held = 4 * BUSY_BULGE_BYTES
  assert busy_pass(held, held) is True and walks() == 1
  # The same standing cache, pass after pass: nothing more to release.
  assert [busy_pass(held, held) for _ in range(5)] == [False] * 5
  assert walks() == 1

  assert busy_pass(held + BUSY_BULGE_BYTES + 1, held) is True and walks() == 2

  # Once the cache falls, the mark follows it back down.
  assert busy_pass(held, BUSY_BULGE_BYTES // 2) is False
  assert busy_pass(BUSY_BULGE_BYTES + 1, BUSY_BULGE_BYTES // 2) is True and walks() == 3


def test_a_bulge_after_a_skipped_pass_is_judged_afresh(pass_environment, monkeypatch):
  sweeper = pass_environment.sweeper
  size, after = pass_environment.file_cache_size, pass_environment.cache_after
  size["bytes"] = after["bytes"] = 4 * BUSY_BULGE_BYTES
  assert sweeper.run(live_chat_ids={"chat-1"})["working_swept"] is True

  after["bytes"] = 0
  with monkeypatch.context() as under_the_floor:
    under_the_floor.setattr(file_cache, "reclaim_accumulated_cache", lambda _data_dir: None)
    assert sweeper.run(live_chat_ids={"chat-1"}) is None

  size["bytes"] = after["bytes"] = BUSY_BULGE_BYTES + 1
  assert sweeper.run(live_chat_ids={"chat-1"})["working_swept"] is True


def test_a_failed_walk_keeps_the_last_list_and_does_not_repeat_every_pass(
  pass_environment, monkeypatch,
):
  pass_environment.sweeper.run(live_chat_ids=())
  attempts = []
  monkeypatch.setattr(file_cache, "files_at_least_in_child",
                      lambda *_a: attempts.append(1))
  pass_environment.clock["now"] += CANDIDATE_REFRESH_SECONDS

  report = pass_environment.sweeper.run(live_chat_ids=())
  pass_environment.sweeper.run(live_chat_ids=())

  assert report["files"] == 4 and len(attempts) == 1


def test_a_first_walk_that_fails_leaves_the_pass_with_nothing_to_advise(
  pass_environment, monkeypatch,
):
  monkeypatch.setattr(file_cache, "files_at_least_in_child", lambda *_a: None)

  assert pass_environment.sweeper.run(live_chat_ids=())["files"] == 0


def test_the_database_is_advised_once_per_long_idle_stretch_and_any_busy_pass_restarts(
  pass_environment,
):
  clock, sweeper = pass_environment.clock, pass_environment.sweeper

  def pass_after(seconds, live=()):
    clock["now"] += seconds
    return sweeper.run(live_chat_ids=live)

  assert pass_after(0)["database_advised_bytes"] is None
  assert pass_after(DATABASE_IDLE_SECONDS - 1)["database_advised_bytes"] is None
  assert pass_after(1)["database_advised_bytes"] == 777
  # Pages read back after it are the working set: the rest of the stretch leaves them.
  assert pass_after(300)["database_advised_bytes"] is None
  assert pass_after(DATABASE_IDLE_SECONDS)["database_advised_bytes"] is None
  assert pass_after(300, live={"chat-1"})["idle"] is False
  assert pass_after(300)["database_advised_bytes"] is None  # idle stretch restarts here
  assert pass_after(DATABASE_IDLE_SECONDS - 1)["database_advised_bytes"] is None
  assert pass_after(1)["database_advised_bytes"] == 777
  assert len(pass_environment.database) == 2


def test_a_scan_that_leaves_the_database_over_budget_is_released_even_while_busy(
  pass_environment,
):
  sweeper, cached = pass_environment.sweeper, pass_environment.database_cached

  cached["bytes"] = DATABASE_RESIDENT_BUDGET_BYTES
  assert sweeper.run(live_chat_ids={"chat-1"})["database_advised_bytes"] is None

  cached["bytes"] = DATABASE_RESIDENT_BUDGET_BYTES + 1
  report = sweeper.run(live_chat_ids={"chat-1"})

  assert report["database_cached_bytes"] == DATABASE_RESIDENT_BUDGET_BYTES + 1
  assert report["database_advised_bytes"] == 777
  assert len(pass_environment.database) == 1


def test_an_unreadable_database_residency_leaves_it_to_the_idle_rule(pass_environment):
  pass_environment.database_cached["bytes"] = None

  report = pass_environment.sweeper.run(live_chat_ids={"chat-1"})

  assert report["database_cached_bytes"] is None
  assert report["database_advised_bytes"] is None


def _tree(tmp_path, *names):
  for name in names:
    (tmp_path / name).mkdir(parents=True, exist_ok=True)
  return tmp_path


def test_cold_data_is_the_volumes_media_transcripts_and_logs(tmp_path):
  roots = sweep_roots(_tree(tmp_path, "chats", "cli-auth", "logs", "contrib"))

  assert roots["cold"] == tuple(tmp_path / name for name in ("chats", "cli-auth", "logs"))


def test_every_other_data_folder_is_idle_only_work_including_one_added_later(tmp_path):
  data = _tree(tmp_path, "contrib", "apps", "agent-scratch", "hetzner-work", "chats")

  working = {str(root) for root in sweep_roots(data)["working"]}

  assert {str(tmp_path / name) for name in ("contrib", "apps", "agent-scratch", "hetzner-work")} <= working
  assert {"/tmp", "/var"} <= working
  assert str(tmp_path / "chats") not in working


def test_sweep_roots_leave_the_database_secrets_and_lock_files_alone(tmp_path):
  untouchable = ("db", "run", "app-secrets", ".vault", "identity-broker")
  data = _tree(tmp_path, "contrib", *untouchable)

  roots = {str(root) for group in sweep_roots(data).values() for root in group}

  assert not roots & {str(tmp_path / name) for name in untouchable}


def test_the_image_is_swept_only_for_the_programs_this_containers_tools_fault_in(tmp_path):
  groups = sweep_roots(_tree(tmp_path, "contrib"))

  stdlib = Path(sysconfig.get_path("stdlib"))
  assert groups["programs"] == (stdlib, Path("/usr/lib"), Path("/usr/local/bin"))
  # The interpreter's own folder is wherever this Python lives (CI's setup-python
  # keeps it under /opt); the equality above already pins it, so leave it out.
  everything = [
    str(root) for group in groups.values() for root in group if root != stdlib
  ]
  assert not any(root.startswith(("/opt", "/app", "/usr/bin", "/usr/share")) for root in everything)


def test_a_missing_data_folder_leaves_only_the_fixed_roots(tmp_path):
  roots = sweep_roots(tmp_path / "missing")

  assert {"/tmp", "/var"} <= {str(root) for root in roots["working"]}
  assert len(roots["working"]) == 4  # /tmp, /var, ~/.cache, ~/.npm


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


def test_the_child_process_lists_each_group_like_the_walk_itself(tmp_path):
  _big_file(tmp_path / "cold" / "nested", "transcript é\nwith a newline")
  _big_file(tmp_path / "working", "tool")
  groups = {name: (tmp_path / name,) for name in ("cold", "working", "missing")}

  assert file_cache.files_at_least_in_child(groups, SWEEP_MIN_FILE_BYTES) == {
    "cold": [tmp_path / "cold" / "nested" / "transcript é\nwith a newline"],
    "working": [tmp_path / "working" / "tool"],
    "missing": [],
  }


def test_a_child_that_cannot_run_reports_no_listing(tmp_path, monkeypatch):
  monkeypatch.setattr(file_cache.sys, "executable", str(tmp_path / "missing-python"))

  assert file_cache.files_at_least_in_child({"cold": (tmp_path,)}, 1) is None
