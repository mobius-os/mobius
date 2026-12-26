"""The explicit database compaction step: it reclaims space only when that is
safe, and says so otherwise."""

import http.server
import importlib.util
import os
import sqlite3
import threading
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compact-database.py"
SPEC = importlib.util.spec_from_file_location("compact_database", SCRIPT)
compact = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(compact)

# No server answers on this port; the health gate must read that as stopped.
NO_SERVER = "http://127.0.0.1:9/api/health"


@pytest.fixture
def database(tmp_path):
  """A WAL database that once held ~4 MiB of text in a column it has since dropped."""
  path = tmp_path / "ultimate.db"
  connection = sqlite3.connect(path)
  connection.execute("PRAGMA journal_mode=WAL")
  connection.execute("CREATE TABLE chats (id TEXT PRIMARY KEY, title TEXT, messages TEXT)")
  connection.executemany("INSERT INTO chats VALUES (?, ?, ?)",
                         [(f"chat-{i}", f"Chat {i}", "x" * 400_000) for i in range(10)])
  connection.commit()
  connection.execute("ALTER TABLE chats DROP COLUMN messages")
  connection.commit()
  connection.close()
  return path


def run(database, *flags, health=NO_SERVER):
  return compact.main(["--database", str(database), "--health-url", health, *flags])


def small_thresholds(monkeypatch):
  monkeypatch.setattr(compact, "WORTH_MIN_BYTES", 1024 * 1024)
  monkeypatch.setattr(compact, "HEADROOM_BYTES", 1024 * 1024)


def test_the_report_changes_nothing_and_names_what_a_run_would_reclaim(database, monkeypatch, capsys):
  small_thresholds(monkeypatch)
  before = database.read_bytes()
  assert run(database) == 0
  assert database.read_bytes() == before
  output = capsys.readouterr().out
  assert "reclaimable" in output and "--vacuum" in output


def test_the_report_warns_when_the_volume_cannot_hold_the_rewrite(database, monkeypatch, capsys):
  small_thresholds(monkeypatch)
  monkeypatch.setattr(compact, "free_bytes", lambda _path: 1024)
  before = database.read_bytes()
  assert run(database) == 0
  assert database.read_bytes() == before
  output = capsys.readouterr().out
  assert "not enough free space" in output and "more bytes free" in output
  assert "--vacuum" not in output


def test_vacuum_turns_on_the_small_steps_that_follow_it(database, monkeypatch):
  small_thresholds(monkeypatch)
  assert run(database, "--vacuum") == 0
  connection = sqlite3.connect(database)
  assert connection.execute("PRAGMA auto_vacuum").fetchone()[0] == 2  # incremental
  connection.close()


def test_vacuum_shrinks_the_file_and_keeps_every_row(database, monkeypatch):
  small_thresholds(monkeypatch)
  before = os.path.getsize(database)
  assert run(database, "--vacuum") == 0
  assert os.path.getsize(database) < before / 4
  with sqlite3.connect(database) as connection:
    assert connection.execute("SELECT COUNT(*) FROM chats").fetchone()[0] == 10
    assert connection.execute("PRAGMA freelist_count").fetchone()[0] == 0
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_it_refuses_while_the_service_answers_and_changes_nothing(database, monkeypatch, capsys):
  small_thresholds(monkeypatch)

  class Healthy(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
      self.send_response(200)
      self.end_headers()
      self.wfile.write(b"ok")

    def log_message(self, *_args):
      pass

  server = http.server.HTTPServer(("127.0.0.1", 0), Healthy)
  threading.Thread(target=server.serve_forever, daemon=True).start()
  try:
    before = database.read_bytes()
    assert run(database, "--vacuum", health=f"http://127.0.0.1:{server.server_port}/api/health") == 2
  finally:
    server.shutdown()
  assert database.read_bytes() == before
  assert "stop it first" in capsys.readouterr().err


def test_it_refuses_when_the_volume_cannot_hold_the_rewrite(database, monkeypatch, capsys):
  small_thresholds(monkeypatch)
  monkeypatch.setattr(compact, "free_bytes", lambda _path: 1024)
  before = database.read_bytes()
  assert run(database, "--vacuum") == 3
  assert database.read_bytes() == before
  assert "not enough free space" in capsys.readouterr().err


def test_it_leaves_a_database_with_little_to_reclaim_alone(database, capsys):
  # The default thresholds ask for 64 MiB; this file has about 4 MiB free.
  before = database.read_bytes()
  assert run(database, "--vacuum") == 0
  assert database.read_bytes() == before
  assert "nothing worth reclaiming" in capsys.readouterr().out


def test_it_refuses_while_any_other_connection_holds_the_database(database, monkeypatch, capsys):
  """The health probe knows only one port; the lock gate needs no port and also
  fails for the service's idle connection."""
  small_thresholds(monkeypatch)
  monkeypatch.setattr(compact, "LOCK_WAIT_MS", 100)
  idle = sqlite3.connect(database, isolation_level=None)
  idle.execute("PRAGMA journal_mode=WAL")
  idle.execute("SELECT COUNT(*) FROM chats").fetchall()
  try:
    before = database.read_bytes()
    assert run(database, "--vacuum") == 2  # The health probe finds nothing listening.
  finally:
    idle.close()
  assert database.read_bytes() == before
  assert "another process has the database open" in capsys.readouterr().err


def test_the_lock_is_held_for_the_whole_vacuum_and_released_after(database, monkeypatch):
  small_thresholds(monkeypatch)
  monkeypatch.setattr(compact, "LOCK_WAIT_MS", 100)
  seen = []
  real = compact.hold_the_database

  def hold_then_probe(connection):
    held = real(connection)
    other = sqlite3.connect(database, timeout=0.1, isolation_level=None)
    try:
      other.execute("SELECT COUNT(*) FROM chats").fetchall()
      seen.append("a second connection could read")
    except sqlite3.OperationalError:
      seen.append("a second connection was locked out")
    finally:
      other.close()
    return held

  monkeypatch.setattr(compact, "hold_the_database", hold_then_probe)
  assert run(database, "--vacuum") == 0
  assert seen == ["a second connection was locked out"]
  with sqlite3.connect(database, timeout=0.1) as after:
    assert after.execute("SELECT COUNT(*) FROM chats").fetchone()[0] == 10


def test_the_temporary_copy_goes_beside_the_database(database, monkeypatch):
  """SQLITE_TMPDIR is read when SQLite loads, too early for the script, so the
  process-wide temporary directory is what must change."""
  small_thresholds(monkeypatch)
  other = sqlite3.connect(":memory:")
  try:
    assert run(database, "--vacuum") == 0
    assert other.execute("PRAGMA temp_store_directory").fetchall() == [(str(database.parent),)]
  finally:
    other.execute("PRAGMA temp_store_directory=''")  # Do not leak it into other tests.
    other.close()


def test_it_refuses_when_the_temporary_copy_cannot_be_placed_beside_the_database(
  database, monkeypatch, capsys,
):
  small_thresholds(monkeypatch)
  monkeypatch.setattr(compact, "keep_temporary_copy_beside", lambda _connection, _path: False)
  before = database.read_bytes()
  assert run(database, "--vacuum") == 3
  assert database.read_bytes() == before
  assert "temporary copy" in capsys.readouterr().err
