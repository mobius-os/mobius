"""Automatic database compaction: one VACUUM in a safe restart, then small steps."""

import logging
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import database, database_compaction as compaction, restart_ledger, startup

MIB = compaction.MIB


@pytest.fixture(autouse=True)
def small_scale(monkeypatch):
  monkeypatch.setattr(compaction, "RESTART_MIN_BYTES", MIB)
  monkeypatch.setattr(compaction, "HEADROOM_BYTES", MIB)
  monkeypatch.setattr(compaction, "RESTART_SPARE_BYTES", MIB)
  monkeypatch.setattr(compaction, "KEEP_FREE_BYTES", MIB)
  monkeypatch.setattr(compaction, "LOCK_WAIT_MS", 100)
  monkeypatch.setattr(compaction, "RELEASE_PAUSE_SECONDS", 0)


def fill(path, *, mode=None, rows=10, deleted=10):
  connection = sqlite3.connect(path)
  if mode:
    connection.execute(f"PRAGMA auto_vacuum={mode}")
  connection.execute("PRAGMA journal_mode=WAL")
  connection.execute("CREATE TABLE chats (id INTEGER PRIMARY KEY, body TEXT)")
  connection.executemany("INSERT INTO chats VALUES (?, ?)",
                         [(i, "x" * 400_000) for i in range(rows + deleted)])
  connection.commit()
  connection.execute("DELETE FROM chats WHERE id >= ?", (rows,))
  connection.commit()
  connection.close()
  return path


def pragma(path, name):
  connection = sqlite3.connect(path)
  try:
    return connection.execute(f"PRAGMA {name}").fetchone()[0]
  finally:
    connection.close()


def rows(path):
  connection = sqlite3.connect(path)
  try:
    return connection.execute("SELECT COUNT(*), SUM(LENGTH(body)) FROM chats").fetchone()
  finally:
    connection.close()


@pytest.fixture
def half_empty(tmp_path):
  return fill(tmp_path / "ultimate.db")


def attempt(path):
  return compaction._attempt_path(path)


def test_a_restart_shrinks_a_half_empty_database_once(half_empty):
  result = compaction.compact_at_restart(half_empty)

  assert result["status"] == "compacted"
  assert result["after_bytes"] < result["before_bytes"] * 0.6
  assert half_empty.stat().st_size == result["after_bytes"]
  assert rows(half_empty) == (10, 4_000_000)
  assert pragma(half_empty, "integrity_check") == "ok"
  assert pragma(half_empty, "journal_mode") == "wal"
  assert not attempt(half_empty).exists()
  # The mode it leaves behind is what makes this the last VACUUM.
  assert compaction.compact_at_restart(half_empty) == {"status": "incremental"}


def test_the_serving_process_gets_its_temporary_directory_back(half_empty):
  compaction.compact_at_restart(half_empty)
  connection = sqlite3.connect(":memory:")
  assert connection.execute("PRAGMA temp_store_directory").fetchall() == []
  connection.close()


def test_a_mostly_full_database_does_not_lengthen_the_restart(tmp_path):
  path = fill(tmp_path / "ultimate.db", rows=20, deleted=4)
  before = path.read_bytes()
  assert compaction.compact_at_restart(path) == {"status": "not_worth_it"}
  assert path.read_bytes() == before


def test_it_leaves_the_database_alone_when_the_volume_is_short(half_empty, monkeypatch):
  monkeypatch.setattr(compaction, "free_bytes", lambda _path: 5 * MIB)
  before = half_empty.read_bytes()
  assert compaction.compact_at_restart(half_empty)["status"] == "no_room"
  assert half_empty.read_bytes() == before
  assert not attempt(half_empty).exists()  # It may try again once there is room.


def test_it_leaves_the_database_alone_while_another_process_has_it(half_empty):
  other = sqlite3.connect(half_empty)
  other.execute("SELECT COUNT(*) FROM chats").fetchall()
  try:
    assert compaction.compact_at_restart(half_empty) == {"status": "in_use"}
  finally:
    other.close()
  assert pragma(half_empty, "auto_vacuum") == 0


def test_running_out_of_time_changes_nothing_and_is_not_repeated(half_empty, monkeypatch):
  monkeypatch.setattr(compaction, "RESTART_REWRITE_SECONDS", -1)
  monkeypatch.setattr(compaction, "_PROGRESS_STEPS", 1)
  size = half_empty.stat().st_size

  assert compaction.compact_at_restart(half_empty)["status"] == "too_slow"
  assert half_empty.stat().st_size == size
  assert rows(half_empty) == (10, 4_000_000)
  assert pragma(half_empty, "integrity_check") == "ok"

  monkeypatch.undo()
  monkeypatch.setattr(compaction, "RESTART_MIN_BYTES", MIB)
  assert compaction.compact_at_restart(half_empty) == {"status": "attempted_recently"}


DIE_IN_THE_VACUUM = """
import itertools, os, sys, time
from types import SimpleNamespace
from app import database_compaction as compaction
compaction.RESTART_MIN_BYTES = compaction.HEADROOM_BYTES = compaction.RESTART_SPARE_BYTES = 1
compaction._PROGRESS_STEPS = 1
looks = itertools.count()
def monotonic():  # The clock is read once before the VACUUM, then during it.
  if next(looks) == 40:
    os._exit(9)
  return 0
compaction.time = SimpleNamespace(monotonic=monotonic, time=time.time)
compaction.compact_at_restart(sys.argv[1])
"""


def test_a_boot_killed_in_the_vacuum_keeps_the_data_and_waits_a_week(half_empty):
  child = subprocess.run([sys.executable, "-c", DIE_IN_THE_VACUUM, str(half_empty)],
                         cwd=Path(compaction.__file__).parents[1])
  assert child.returncode == 9
  assert rows(half_empty) == (10, 4_000_000)
  assert pragma(half_empty, "integrity_check") == "ok"
  assert compaction.compact_at_restart(half_empty) == {"status": "attempted_recently"}

  old = time.time() - compaction.RETRY_AFTER_SECONDS - 60
  os.utime(attempt(half_empty), (old, old))
  assert compaction.compact_at_restart(half_empty)["status"] == "compacted"


def test_the_clock_is_read_often_enough_for_large_rows(tmp_path, monkeypatch):
  """A transcript-sized row costs only a few SQLite steps to copy."""
  path = fill(tmp_path / "ultimate.db", rows=400, deleted=400)
  monkeypatch.setattr(compaction, "RESTART_REWRITE_SECONDS", -1)
  assert compaction.compact_at_restart(path)["status"] == "too_slow"


def test_nothing_happens_without_a_database_or_a_place_for_the_copy(
  half_empty, tmp_path, monkeypatch,
):
  assert compaction.compact_at_restart(tmp_path / "none.db") == {"status": "absent"}
  monkeypatch.setattr(compaction, "keep_temporary_copy_beside", lambda *_args: False)
  assert compaction.compact_at_restart(half_empty) == {"status": "no_temporary_directory"}
  assert pragma(half_empty, "auto_vacuum") == 0


def test_small_steps_return_free_pages_and_keep_some_for_reuse(tmp_path):
  path = fill(tmp_path / "ultimate.db", mode="INCREMENTAL")
  before = path.stat().st_size

  result = compaction.release_free_pages(path)

  assert result["status"] == "completed" and result["released_bytes"] > 2 * MIB
  assert path.stat().st_size == before - result["released_bytes"]
  assert pragma(path, "freelist_count") * pragma(path, "page_size") == MIB
  assert rows(path) == (10, 4_000_000)
  assert compaction.release_free_pages(path) == {"status": "completed", "released_bytes": 0}


def test_a_pass_out_of_time_stops_and_the_next_one_continues(tmp_path, monkeypatch):
  path = fill(tmp_path / "ultimate.db", mode="INCREMENTAL")
  monkeypatch.setattr(compaction, "RELEASE_SECONDS", -1)
  assert compaction.release_free_pages(path) == {"status": "incomplete", "released_bytes": 0}
  monkeypatch.setattr(compaction, "RELEASE_SECONDS", 60)
  assert compaction.release_free_pages(path)["status"] == "completed"


def test_small_steps_do_nothing_to_a_database_in_the_older_mode(half_empty):
  before = half_empty.read_bytes()
  assert compaction.release_free_pages(half_empty) == {
    "status": "not_incremental", "released_bytes": 0,
  }
  assert half_empty.read_bytes() == before


@pytest.mark.parametrize("already_opened", [False, True])
def test_a_new_database_starts_in_incremental_mode(tmp_path, already_opened):
  path = tmp_path / "ultimate.db"
  if already_opened:  # The entrypoint's own checks write the header page first.
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.close()

  assert compaction.prepare_new_database(path) is True
  assert compaction.prepare_new_database(path) is False
  fill(path)
  assert pragma(path, "auto_vacuum") == compaction.INCREMENTAL


def test_a_database_with_tables_is_not_touched_by_the_new_database_step(half_empty):
  before = half_empty.read_bytes()
  assert compaction.prepare_new_database(half_empty) is False
  assert half_empty.read_bytes() == before


@pytest.mark.parametrize(("record", "expected"), [
  ({"nonce": "n"}, True),
  ({"nonce": "n", "cause": "host_stop"}, False),
  ({"nonce": "n", "action": "external_cutover"}, False),
  (None, False),
])
def test_only_an_in_app_restart_shrinks(half_empty, monkeypatch, record, expected):
  monkeypatch.setattr(database, "main_database_file", lambda: str(half_empty))
  monkeypatch.setattr(restart_ledger, "_boot_acknowledgement", lambda *_a, **_k: record)
  startup._compact_database(SimpleNamespace(logger=logging.getLogger("test")))
  assert (pragma(half_empty, "auto_vacuum") == compaction.INCREMENTAL) is expected


def test_the_shrink_runs_before_anything_keeps_the_database_open():
  names = [task.name for task in startup.DATABASE_STARTUP_TASKS]
  assert names.index("compact database") < names.index("settle launcher sessions")
  assert names.index("compact database") < names.index("start chat writer")
