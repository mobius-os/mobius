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
