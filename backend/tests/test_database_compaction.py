"""Free database pages go back to the filesystem in small steps."""

import sqlite3
import threading

import pytest

from app import database_compaction as compaction

MIB = compaction.MIB


@pytest.fixture(autouse=True)
def small_scale(monkeypatch):
  monkeypatch.setattr(compaction, "KEEP_FREE_BYTES", MIB)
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


def test_small_steps_return_free_pages_and_keep_some_for_reuse(tmp_path):
  path = fill(tmp_path / "ultimate.db", mode="INCREMENTAL")
  before = path.stat().st_size

  result = compaction.release_free_pages(path, threading.Event())

  assert result["status"] == "completed" and result["released_bytes"] > 2 * MIB
  assert path.stat().st_size == before - result["released_bytes"]
  assert pragma(path, "freelist_count") * pragma(path, "page_size") == MIB
  assert rows(path) == (10, 4_000_000)
  assert compaction.release_free_pages(path, threading.Event()) == {"status": "completed", "released_bytes": 0}


def test_a_pass_out_of_time_stops_and_the_next_one_continues(tmp_path, monkeypatch):
  path = fill(tmp_path / "ultimate.db", mode="INCREMENTAL")
  monkeypatch.setattr(compaction, "RELEASE_SECONDS", -1)
  assert compaction.release_free_pages(path, threading.Event()) == {"status": "incomplete", "released_bytes": 0}
  monkeypatch.setattr(compaction, "RELEASE_SECONDS", 60)
  assert compaction.release_free_pages(path, threading.Event())["status"] == "completed"


def test_a_pass_stops_when_the_server_does(tmp_path):
  path = fill(tmp_path / "ultimate.db", mode="INCREMENTAL")
  stop = threading.Event()
  stop.set()
  assert compaction.release_free_pages(path, stop) == {"status": "incomplete", "released_bytes": 0}


def test_a_pass_gives_way_to_another_writer(tmp_path, monkeypatch):
  monkeypatch.setattr(compaction.sqlite_policy, "connection_pragmas", lambda: ("PRAGMA busy_timeout=50",))
  path = fill(tmp_path / "ultimate.db", mode="INCREMENTAL")
  writer = sqlite3.connect(path, isolation_level=None)
  writer.execute("BEGIN IMMEDIATE")
  try:
    result = compaction.release_free_pages(path, threading.Event())
  finally:
    writer.close()
  assert result == {"status": "busy", "released_bytes": 0}


def test_small_steps_do_nothing_to_a_database_in_the_older_mode(half_empty):
  before = half_empty.read_bytes()
  assert compaction.release_free_pages(half_empty, threading.Event()) == {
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
