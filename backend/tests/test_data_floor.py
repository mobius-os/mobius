"""The upgrade floor: older databases are refused before anything writes."""

import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import main as main_module
from app.data_floor import (
  FLOOR_COMMIT, FLOOR_MIGRATIONS, FLOOR_VERSION, data_floor_refusal, holds_saved_data,
)

FIRST_ID = min(FLOOR_MIGRATIONS)
LAST_ID = max(FLOOR_MIGRATIONS)


def _url(path: Path) -> str:
  return f"sqlite:///{path}"


def _database(path: Path, ledger=None, *, wal: bool = False, owned: bool = True) -> Path:
  """An owner account plus, unless ``ledger`` is None, a ledger of those IDs."""
  connection = sqlite3.connect(path)
  if wal:
    connection.execute("PRAGMA journal_mode=WAL")
  connection.execute("CREATE TABLE owner (id INTEGER PRIMARY KEY)")
  if owned:
    connection.execute("INSERT INTO owner VALUES (1)")
  if ledger is not None:
    connection.execute(
      "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT)"
    )
    connection.executemany(
      "INSERT INTO schema_migrations VALUES (?, '2026-12-25')",
      [(version,) for version in ledger],
    )
  connection.commit()
  connection.close()
  return path


def _snapshot(directory: Path) -> dict:
  return {
    path.name: (path.read_bytes(), path.stat().st_mtime_ns)
    for path in directory.iterdir()
  }


REPO = Path(__file__).resolve().parents[2]


def _git(*args: str) -> subprocess.CompletedProcess:
  return subprocess.run(
    ["git", "-C", str(REPO), *args], capture_output=True, text=True, check=False,
  )


def _floor_source(path: str) -> str | None:
  shown = _git("show", f"{FLOOR_COMMIT}:{path}")
  return shown.stdout if shown.returncode == 0 else None


def _ids_in(source: str, name: str) -> set[str]:
  block = source[source.index(f"\n{name} = "):]
  block = block[:block.index("\n)") if name == "_SCHEMA_MIGRATIONS" else block.index("\n})")]
  pattern = r'^\s*\(\s*"([^"]+)"' if name == "_SCHEMA_MIGRATIONS" else r'^\s*"([^"]+)",'
  return set(re.findall(pattern, block, re.M))


def test_the_frozen_ids_are_what_a_database_at_the_floor_holds():
  """FLOOR_MIGRATIONS is the floor release's migration list plus its own floor's
  IDs, so a raise only adds. Needs the release branch's history."""
  if _git("cat-file", "-e", f"{FLOOR_COMMIT}^{{commit}}").returncode != 0:
    pytest.skip(f"this clone lacks {FLOOR_COMMIT}: git fetch origin stable")
  held = _ids_in(_floor_source("backend/app/schema_migrations.py"), "_SCHEMA_MIGRATIONS")
  if (earlier := _floor_source("backend/app/data_floor.py")) is not None:
    held |= _ids_in(earlier, "FLOOR_MIGRATIONS")
  assert held == FLOOR_MIGRATIONS
  tag = _git("rev-parse", "--verify", "--quiet", f"refs/tags/{FLOOR_VERSION}^{{commit}}")
  if tag.returncode == 0:
    assert tag.stdout.strip() == FLOOR_COMMIT


def test_a_database_this_version_creates_meets_the_floor(tmp_path, monkeypatch):
  """A new install's ledger must hold every floor ID, or its next start is
  refused. Their migrations are deleted, so run_migrations records them once
  the baseline schema is in place (COMPATIBILITY.md)."""
  from sqlalchemy import create_engine
  from app import models
  from app.schema_migrations import run_migrations

  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  path = tmp_path / "new.db"
  engine = create_engine(_url(path))
  models.Base.metadata.create_all(bind=engine)
  run_migrations(engine)
  engine.dispose()
  with sqlite3.connect(path) as connection:
    recorded = {version for (version,) in connection.execute(
      "SELECT version FROM schema_migrations"
    )}
    # A first start cut off before the floor is recorded has to look unused.
    assert not holds_saved_data(connection.execute)
  assert FLOOR_MIGRATIONS <= recorded


def test_a_new_install_passes_and_no_database_is_created(tmp_path):
  assert data_floor_refusal(_url(tmp_path / "db" / "ultimate.db")) is None
  assert data_floor_refusal("sqlite://") is None
  assert list(tmp_path.iterdir()) == []


def test_an_empty_database_is_a_new_install(tmp_path):
  empty = tmp_path / "empty.db"
  sqlite3.connect(empty).close()
  assert data_floor_refusal(_url(empty)) is None


def test_a_first_start_cut_off_during_its_migrations_can_continue(tmp_path):
  for name, ledger in (("no-ledger.db", None), ("part.db", {FIRST_ID})):
    path = _database(tmp_path / name, ledger, owned=False)
    assert data_floor_refusal(_url(path)) is None


@pytest.mark.parametrize("table", ["chats", "received_project_invites", "a table"])
def test_saved_data_without_an_owner_is_not_a_new_install(tmp_path, table):
  """Part of a backup: recording the ledger would hide the work it lacks."""
  for name, ledger in (("no-ledger.db", None), ("part.db", {FIRST_ID})):
    path = _database(tmp_path / name, ledger, owned=False)
    with sqlite3.connect(path) as connection:
      connection.execute(f'CREATE TABLE "{table}" (id TEXT PRIMARY KEY)')
      assert data_floor_refusal(_url(path)) is None
      connection.execute(f"INSERT INTO \"{table}\" VALUES ('kept')")
    assert data_floor_refusal(_url(path)).reason == "data_floor_not_met"


def test_the_exact_floor_ledger_passes(tmp_path):
  path = _database(tmp_path / "v004.db", FLOOR_MIGRATIONS)
  assert data_floor_refusal(_url(path)) is None


def test_later_and_local_ids_are_allowed(tmp_path):
  extra = {"0145_later_upstream_step", "0079_core_local_step", "data_0001_local"}
  path = _database(tmp_path / "superset.db", FLOOR_MIGRATIONS | extra)
  assert data_floor_refusal(_url(path)) is None


def test_one_missing_id_is_refused_and_named(tmp_path):
  path = _database(tmp_path / "old.db", FLOOR_MIGRATIONS - {LAST_ID})
  refusal = data_floor_refusal(_url(path))
  assert refusal.reason == "data_floor_not_met"
  assert refusal.message.startswith(
    f"This Möbius has data from a version older than {FLOOR_VERSION}, which "
    "this version cannot read. Your data has not been changed. To keep using "
    "Möbius, go back to the version you used before this update. "
    f"{FLOOR_VERSION} (commit {FLOOR_COMMIT}) has to run on this data once "
  )
  assert refusal.message.endswith(
    f"1 of the {len(FLOOR_MIGRATIONS)} {FLOOR_VERSION} upgrade steps are "
    f"missing, the first is {LAST_ID}."
  )
  # Older updaters keep the last 2000 characters of the check's output, a
  # restart check the last 1200; the traceback line before it must not matter.
  assert len(refusal.message) < 700
  assert "\n" not in refusal.message


def test_an_owned_database_without_a_ledger_is_refused(tmp_path):
  path = _database(tmp_path / "pre-ledger.db")
  assert data_floor_refusal(_url(path)).message.endswith(
    f"{len(FLOOR_MIGRATIONS)} of the {len(FLOOR_MIGRATIONS)} {FLOOR_VERSION} upgrade steps "
    f"are missing, the first is {FIRST_ID}."
  )


def test_rows_still_in_the_write_ahead_log_are_read_without_writing(tmp_path):
  path = _database(tmp_path / "live.db", FLOOR_MIGRATIONS - {LAST_ID}, wal=True)
  writer = sqlite3.connect(path)
  try:
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("INSERT INTO schema_migrations VALUES (?, 'now')", (LAST_ID,))
    writer.commit()
    main_file_only = tmp_path / "main-file-only"
    main_file_only.mkdir()
    shutil.copy(path, main_file_only / "live.db")
    assert data_floor_refusal(_url(main_file_only / "live.db")) is not None
    database_and_log = {
      name: (tmp_path / name).read_bytes() for name in ("live.db", "live.db-wal")
    }
    assert data_floor_refusal(_url(path)) is None
    assert {
      name: (tmp_path / name).read_bytes() for name in database_and_log
    } == database_and_log
  finally:
    writer.close()


def test_a_refusal_changes_no_file_and_creates_none(tmp_path):
  _database(tmp_path / "old.db", FLOOR_MIGRATIONS - {FIRST_ID}, wal=True)
  before = _snapshot(tmp_path)
  assert data_floor_refusal(_url(tmp_path / "old.db")) is not None
  assert _snapshot(tmp_path) == before


def test_a_symlinked_database_is_read_with_its_log(tmp_path):
  (tmp_path / "real").mkdir()
  path = _database(tmp_path / "real" / "live.db", FLOOR_MIGRATIONS - {LAST_ID}, wal=True)
  link = tmp_path / "ultimate.db"
  link.symlink_to(path)
  writer = sqlite3.connect(path)
  try:
    writer.execute("INSERT INTO schema_migrations VALUES (?, 'now')", (LAST_ID,))
    writer.commit()
    assert data_floor_refusal(_url(link)) is None
  finally:
    writer.close()


def test_a_database_folder_it_may_not_open_is_refused(tmp_path, monkeypatch, caplog):
  def denied(_path):
    raise PermissionError(13, "Permission denied", str(tmp_path / "ultimate.db"))
  monkeypatch.setattr(Path, "is_file", denied)
  refusal = data_floor_refusal(_url(tmp_path / "ultimate.db"))
  assert refusal.reason == "database_not_checked"
  assert refusal.message.startswith("This Möbius could not read its database")
  # Served before sign-in: the path is only in the server log.
  assert str(tmp_path) not in refusal.message
  assert str(tmp_path) in caplog.text


def test_a_database_it_cannot_read_is_refused(tmp_path):
  path = tmp_path / "ultimate.db"
  path.write_bytes(b"not a database" * 100)
  refusal = data_floor_refusal(_url(path))
  assert refusal.reason == "database_not_checked"
  assert refusal.message.startswith("This Möbius could not read its database")
  assert path.read_bytes() == b"not a database" * 100


def test_an_immutable_read_that_fails_is_tried_once_more_read_only(tmp_path, monkeypatch):
  """A writer may create the log between the check for it and the read."""
  from app import data_floor

  path = _database(tmp_path / "v004.db", FLOOR_MIGRATIONS)
  opened = []
  connect = sqlite3.connect

  def flaky(target, **kwargs):
    opened.append(target.rpartition("?")[2])
    if target.endswith("immutable=1"):
      raise sqlite3.DatabaseError("database disk image is malformed")
    return connect(target, **kwargs)

  monkeypatch.setattr(data_floor.sqlite3, "connect", flaky)
  assert data_floor_refusal(_url(path)) is None
  assert opened == ["mode=ro&immutable=1", "mode=ro"]


def test_a_database_other_than_an_sqlite_file_is_refused():
  refusal = data_floor_refusal("postgresql://mobius:secret@db.internal/mobius")
  assert "other than an SQLite file" in refusal.message
  assert refusal.reason == "database_not_checked"
  assert "db.internal" not in refusal.message


@pytest.fixture
def old_database(tmp_path, monkeypatch):
  """Point this process's settings at a database older than the floor."""
  path = _database(tmp_path / "old.db", FLOOR_MIGRATIONS - {LAST_ID})
  monkeypatch.setattr(main_module.settings, "database_url", _url(path))
  return path


@pytest.mark.asyncio
async def test_startup_refuses_before_its_first_write(old_database, monkeypatch):
  def wrote(name):
    def record(*_args, **_kwargs):
      pytest.fail(f"{name} ran before the data floor refused")
    return record

  for target in (
    "app.main.install_platform_warning_log",
    "app.helper_hosts.end_orphaned_hosts",
    "app.storage_guard.release_reserve_at_boot",
    "app.startup.run_startup_plan",
    "app.runtime_supervisors.RuntimeSupervisors",
  ):
    monkeypatch.setattr(target, wrote(target))
  monkeypatch.setattr(main_module, "_DATABASE_BOOT_RESULT", None)
  before = _snapshot(old_database.parent)

  async with main_module.lifespan(SimpleNamespace(state=SimpleNamespace())):
    degraded = main_module._database_degraded_payload()
    assert degraded == {
      "reason": "data_floor_not_met",
      "detail": data_floor_refusal(_url(old_database)).message,
    }

  assert _snapshot(old_database.parent) == before


def test_the_degraded_api_explains_the_refusal(client, monkeypatch):
  from app.startup import DatabaseBootResult

  monkeypatch.setattr(main_module, "_DATABASE_BOOT_RESULT", DatabaseBootResult(
    failure_reason="data_floor_not_met", detail="Explained.",
  ))
  response = client.get("/api/auth/status")
  assert response.status_code == 503
  assert response.json() == {"detail": "Explained.", "reason": "data_floor_not_met"}


def test_the_version_route_names_the_reason_for_the_shell(client, monkeypatch):
  """A signed-in shell opens on /api/version, and words the reason itself."""
  from app.startup import DatabaseBootResult

  monkeypatch.setattr(main_module, "_DATABASE_BOOT_RESULT", None)
  assert client.get("/api/version").json()["degraded_reason"] is None

  monkeypatch.setattr(main_module, "_DATABASE_BOOT_RESULT", DatabaseBootResult(
    failure_reason="data_floor_not_met", detail="Explained.",
  ))
  response = client.get("/api/version")
  assert response.status_code == 200
  assert response.json()["degraded_reason"] == "data_floor_not_met"
  assert "Explained." not in response.text


# How each updater and image judges a candidate: the entrypoint's boot probe
# since August 2026 (and every updater since October), and the bare import that
# older updaters and images run.
PROBES = {
  "entrypoint": "import app.main; from app.routes import require_all_routers_loaded; "
                "require_all_routers_loaded()",
  "import_only": "import app.main",
}


def _probe(script: str, database: Path) -> subprocess.CompletedProcess:
  from app.restart_util import _probe_env

  env = _probe_env()
  env["DATABASE_URL"] = _url(database)
  return subprocess.run(
    [sys.executable, "-c", script],
    cwd=REPO / "backend", env=env, capture_output=True, text=True, timeout=120,
  )


@pytest.mark.parametrize("probe", sorted(PROBES))
def test_every_probe_refuses_and_ends_with_the_reason(tmp_path, probe):
  path = _database(tmp_path / "old.db", FLOOR_MIGRATIONS - {LAST_ID}, wal=True)
  before = _snapshot(tmp_path)
  result = _probe(PROBES[probe], path)
  assert result.returncode != 0
  assert result.stderr.strip().splitlines()[-1] == (
    f"RuntimeError: {data_floor_refusal(_url(path)).message}"
  )
  assert _snapshot(tmp_path) == before


def test_the_server_imports_on_old_data_to_explain_it(tmp_path):
  """Only the server (uvicorn) gets past the import; its lifespan refuses."""
  path = _database(tmp_path / "old.db", FLOOR_MIGRATIONS - {LAST_ID})
  result = _probe("import uvicorn, app.main", path)
  assert result.returncode == 0, result.stderr[-2000:]


def test_probes_pass_on_data_at_the_floor(tmp_path):
  path = _database(tmp_path / "current.db", FLOOR_MIGRATIONS)
  result = _probe(PROBES["import_only"], path)
  assert result.returncode == 0, result.stderr[-2000:]


def test_an_updaters_startup_check_ends_with_the_refusal(tmp_path, monkeypatch):
  """Older updaters keep only the end of the check's output."""
  from app.restart_util import run_candidate_startup_check

  path = _database(tmp_path / "old.db", FLOOR_MIGRATIONS - {LAST_ID})
  monkeypatch.setenv("DATABASE_URL", _url(path))
  before = _snapshot(tmp_path)
  error = run_candidate_startup_check(Path(__file__).resolve().parents[1])
  assert error.splitlines()[-1] == (
    f"RuntimeError: {data_floor_refusal(_url(path)).message}"
  )
  assert _snapshot(tmp_path) == before
