"""Shared test fixtures."""

import os
import socketserver
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.pool import Pool

# Never turn a live application process into a test runner. This check must
# happen before the test overrides below: docker exec inherits production's
# DATA_DIR/DATABASE_URL, while supported disposable runtimes explicitly attest
# that the same production-shaped path belongs to an isolated test volume.
_inherited_data_dir = os.environ.get("DATA_DIR", "").rstrip("/")
_inherited_database_url = os.environ.get("DATABASE_URL", "")
if (
  os.environ.get("MOBIUS_TEST_DATABASE_ISOLATED") != "1"
  and _inherited_data_dir == "/data"
  and "/data/db/" in _inherited_database_url
):
  pytest.exit(
    "Refusing to run pytest against the live Mobius runtime. "
    "Use scripts/test.sh or docker-compose.test.yml.",
    returncode=2,
  )

# Set env vars before importing app modules.
_tmp = tempfile.mkdtemp()
_TEST_SECRET_KEY = "test-secret-key-at-least-32-characters-long"
os.environ["SECRET_KEY"] = _TEST_SECRET_KEY
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.db"
os.environ["DATA_DIR"] = _tmp
os.environ["DOMAIN"] = "localhost"
os.environ["FRONTEND_ORIGIN"] = "http://localhost:5173"
os.environ["MOBIUS_TEST_RUNTIME"] = "1"
os.environ["MOBIUS_TEST_DATABASE_ISOLATED"] = "1"
# Fail closed when pytest is launched from inside a running production
# container. DATA_DIR isolates Python file writes, but subprocess-facing
# defaults historically still pointed at the live service and /data/apps.
os.environ["MOBIUS_APP_BASE"] = f"{_tmp}/apps"
os.environ["API_BASE_URL"] = "http://127.0.0.1:9"
os.environ["MOEBIUS_SKIP_BOOTSTRAP"] = "1"
# Every Claude turn starts and closes its own process unless a test opts in to
# keeping it for the chat's next turn (test_claude_warm_processes.py).
os.environ["MOBIUS_CLAUDE_WARM_PROCESSES"] = "0"
# A test started in a managed container must neither adopt its live account
# nor call its root-owned broker. Managed-login tests opt in with local fakes.
os.environ["MOBIUS_SSO_ISSUER"] = ""
# A server on a developer's staging side exports this to its children.
os.environ["MOBIUS_IDENTITY_ISSUER"] = ""
os.environ["MOBIUS_SSO_INSTANCE_ID"] = ""
os.environ["MOBIUS_IDENTITY_BROKER_SOCKET"] = f"{_tmp}/no-identity-broker.sock"
# Restart admission asks the image's baked checkout for its package verdict;
# a test must never run the live image's code against its fixtures.
os.environ["MOBIUS_BAKED_BACKEND"] = f"{_tmp}/no-baked-backend"
# Nor may it inherit a Railway host's deployment identity: those markers switch
# update, domain, and version behavior. Railway tests opt in with monkeypatch.
for _name in [name for name in os.environ if name.startswith("RAILWAY_")]:
  del os.environ[_name]

# DATA_DIR above isolates derived paths only; a hardcoded /data write would
# still hit a host's live volume and pass here while CI degrades. Deny those
# writes before any app module (or its import-time startup code) loads.
from tests import data_write_guard as _data_write_guard

_data_write_guard.install(
  str(Path(__file__).resolve().parents[2]), _tmp, tempfile.gettempdir(),
)

# Production entrypoint proves the image-owned filesystem half before FastAPI
# starts. Reproduce that boundary in the host-only runtime so startup can
# combine it with the configured test database migration.
_file_receipt = (
  Path(_tmp) / ".migration-receipts" / "app-identity-files-v1"
)
_file_receipt.parent.mkdir(parents=True, exist_ok=True)
_file_receipt.touch()

# Ensure the baked static dir exists with an index.html carrying the
# __mobius-theme__ slot BEFORE importing app.main — main.py registers the SPA
# fallback route (which GET / hits) only when the static dir is present at
# import. In production this dir is the Vite build baked into the image; in
# dev/test it's absent, so test_index_theme_slot.py (which exercises the
# theme-as-data JSON slot through the real GET / path) needs this stub. Only
# created when missing, so a real build is never clobbered.
from pathlib import Path as _Path

_static = _Path(_tmp) / "static"
# The warm publisher validates emitted JavaScript with a checked-in Node
# script. Production uses /data/platform/frontend; host CI must point at the
# checkout under test before importing app.frontend_watcher.
os.environ["MOBIUS_FRONTEND_DIR"] = str(
  _Path(__file__).resolve().parents[2] / "frontend"
)
# main.py resolves its baked static dir to /app/static (the image path) unless
# MOBIUS_BAKED_STATIC_DIR overrides it — off the host that path is absent, so
# point the override at the stub below (created before app.main imports).
os.environ["MOBIUS_BAKED_STATIC_DIR"] = str(_static)
os.environ["MOBIUS_BUILD_INFO_PATH"] = str(_Path(_tmp) / "missing-build-info.json")
os.environ["MOBIUS_IMAGE_LINEAGE_PATH"] = str(_Path(_tmp) / "missing-platform-lineage")
os.environ["MOBIUS_SERVING_SOURCE_FILE"] = str(_Path(_tmp) / "serving-source")
os.environ["MOBIUS_SERVING_SHA_FILE"] = str(_Path(_tmp) / "serving-sha")
if not (_static / "index.html").is_file():
  (_static / "assets").mkdir(parents=True, exist_ok=True)
  (_static / "index.html").write_text(
    "<!doctype html><html lang=\"en\"><head>"
    "<meta name=\"theme-color\" content=\"#0d0d0d\" />"
    "<script type=\"application/json\" id=\"__mobius-theme__\"></script>"
    "</head><body style=\"margin:0;background:var(--bg,#0d0d0d)\">"
    "<div id=\"root\"></div></body></html>",
    encoding="utf-8",
  )

from app.database import Base, engine, open_wal_anchor

# Environment overrides cannot retarget an engine or Settings singleton that
# an earlier collected module already imported. Check the actual bind before
# loading the application or allowing either schema-reset fixture to run.
if (
  engine.url.get_backend_name() != "sqlite"
  or not engine.url.database
  or Path(engine.url.database).resolve() != Path(_tmp, "test.db").resolve()
):
  pytest.exit(
    "Refusing schema reset outside the fixture-owned database. "
    "An application engine was imported before test isolation; "
    "use scripts/wt-pytest.sh and import fixtures before app modules.",
    returncode=2,
  )


def _skip_fsync(connection, _record):
  connection.execute("PRAGMA synchronous=OFF")


# Test databases are thrown away, so their commits need not reach the disk. The
# app's engine sets synchronous=FULL in its own listener, which runs after a
# listener on every pool, so it needs one of its own.
event.listen(Pool, "connect", _skip_fsync)
event.listen(engine, "connect", _skip_fsync)

# shutdown() waits for the serving loop's next poll: half a second by default,
# at the end of every test that runs a local HTTP server.
socketserver.BaseServer.serve_forever.__defaults__ = (0.01,)

from app.data_floor import FLOOR_MIGRATIONS
from app.schema_baseline import create_baseline_schema
from app.schema_migrations import _SCHEMA_MIGRATIONS, _ensure_migration_ledger
from app import main as main_module
from app.main import app
from app.routes import auth as auth_module
from app.routes.auth import _limiter as auth_limiter
from app.routes.contribution_relay import _limiter as contribution_relay_limiter
from app.routes.github import _limiter as github_limiter
from app.routes.github_access import _limiter as github_access_limiter
from app.routes.notifications import limiter as notifications_limiter

# platform_boot is image-owned boot code that runs before Settings exists, so
# its /data paths are literal by design. Point them at the test DATA_DIR.
from app import platform_boot as _platform_boot

_platform_boot.UNREADY_BOOTS = Path(_tmp) / ".platform-unready-boots.json"
_platform_boot.BOOT_LOG = Path(_tmp) / "logs" / "platform-boot.jsonl"

# The saved release channel decides which release every updater test follows;
# never the host's own choice.
from app import platform_channel as _platform_channel

_platform_channel.STATE_PATH = Path(_tmp) / ".platform-channel.json"

# The owner_token fixture provisions a password-holding owner for about a third
# of the suite, and each production-cost hash takes ~0.2 s of CPU. Tests check
# hash format and verification, not the work factor, so use bcrypt's minimum.
# test_password_hashing.py proves the shipped cost in a fresh interpreter.
from app import auth as _password_auth

_password_auth.BCRYPT_ROUNDS = 4

# Disable rate limiters during tests. A CI shard imports only its own test
# files, so a limiter one test file switches off at import is switched off
# here for every file.
app.state.limiter.enabled = False
auth_limiter.enabled = False
contribution_relay_limiter.enabled = False
github_limiter.enabled = False
github_access_limiter.enabled = False
notifications_limiter.enabled = False


@pytest.fixture(autouse=True)
def _test_secret_key_in_environment():
  """A test that runs the app lifespan withholds SECRET_KEY from the process
  environment, as production does; later tests that rebuild settings still
  need the fixed test key there."""
  yield
  os.environ["SECRET_KEY"] = _TEST_SECRET_KEY


@pytest.fixture(autouse=True)
def _thread_turns_as_python_sets_them():
  """The app lifespan shortens thread turns for its whole process."""
  before = sys.getswitchinterval()
  yield
  sys.setswitchinterval(before)


@pytest.fixture(autouse=True)
def _fresh_update_discovery():
  """Update-check reuses a recent upstream fetch per repo, source and recorded
  upstream. Tests reuse app paths and produce identical commits, so each one
  starts without an earlier test's discovery."""
  from app.routes import apps as apps_routes
  apps_routes._discovered_commits.clear()


@pytest.fixture(autouse=True)
def _fresh_status_reuse():
  """Settings reads reuse a recent release lookup, probed CLI versions and
  facts fixed by exact commit ids. Tests stub each of those sources
  differently, so each test starts without an earlier test's answers."""
  from app import deployment_control, platform_update
  from app.routes import settings as settings_routes
  deployment_control._reset_release_cache_for_tests()
  platform_update._ancestry_cache.clear()
  platform_update._commit_timestamps.clear()
  settings_routes._cli_versions.clear()


@pytest.fixture(autouse=True)
def real_end_orphaned_hosts(monkeypatch):
  """Keep the app lifespan's boot sweep from ending processes outside the test.

  ``end_orphaned_hosts`` scans every process on the machine. Tests that enter
  the real lifespan would otherwise end helper hosts that a parallel xdist
  worker's test has just staged as orphans, failing that test intermittently.
  The sweep's own test requests this fixture and calls the real function on a
  scan limited to its processes.
  """
  from app import helper_hosts
  real = helper_hosts.end_orphaned_hosts
  monkeypatch.setattr(helper_hosts, "end_orphaned_hosts", lambda: 0)
  return real


@pytest.fixture(autouse=True)
def no_real_download_exit(monkeypatch):
  """Shared projects' rooms and builds get the download exit's address
  without starting the real one (``egress_proxy``)."""
  from app import egress_proxy
  monkeypatch.setattr(egress_proxy, "address", lambda: ("127.0.0.1", 18129))


@pytest.fixture(autouse=True)
def idle_storage_guard(monkeypatch):
  """Keep the app lifespan's storage guard from acting on the real machine.

  A real guard would allocate a 256 MiB recovery reserve in each test's data
  directory and, on a low volume, stop agent commands outside the test. The
  supervisor still owns a live task, so readiness is unchanged; the guard's
  own tests drive ``tick`` directly.
  """
  import asyncio
  from app import storage_guard

  async def idle(self):
    await asyncio.Event().wait()

  monkeypatch.setattr(storage_guard.StorageGuard, "run", idle)


@pytest.fixture(autouse=True)
def roomy_turn_admission(monkeypatch):
  """Admit agent turns whatever the test host's real RAM, disk and processes.

  Turn admission and the continuation sweep's resource check otherwise read
  the machine running the suite, so a busy host would hold turns that a test
  expects to start. Admission's own tests pass a ``status_reader`` or replace
  this stub with the pressure they mean.
  """
  from app import agent_admission

  monkeypatch.setattr(agent_admission, "resource_status", lambda _data_dir: {})


@pytest.fixture
def allow_local_test_remotes(monkeypatch):
  """For tests that stand in for GitHub with local bare repositories.

  Production contribution Git allows only https. Only the test modules that
  need local remotes opt in, so the rest of the suite would catch production
  code that relied on local transport.
  """
  from app import server_git
  monkeypatch.setattr(server_git, "_ALLOWED_PROTOCOLS", "https:file")


@pytest.fixture(autouse=True)
def _isolate_git_env(monkeypatch, tmp_path, tmp_path_factory):
  """Keep the per-app-git tests' `git` subprocesses hermetic.

  app_git tests run `git init/commit/merge` against a repo in tmp_path via
  `git -C <tmp>`. But git EXPORTS `GIT_DIR` (and friends) into a hook's
  environment, and those env vars OVERRIDE `-C` — so when the suite runs
  inside the pre-push hook, the tests' git ops silently operate on the
  enclosing mobius repo instead, flipping `core.bare` and committing stray
  "Initialize app repo" commits (and failing). Scrub the inherited git env
  and pin global config to a per-test file plus system config to /dev/null,
  with a ceiling so every test git op is fully isolated, whether the suite
  runs from a shell or a git hook. The global config must be a regular
  disposable path: ``git config --global`` uses an atomic lock-and-replace,
  so pointing it at /dev/null can replace the device inside a privileged test
  container and poison every later Git command in that process.
  """
  for var in (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR", "GIT_NAMESPACE",
  ):
    monkeypatch.delenv(var, raising=False)
  # A commit ends with `git maintenance run --auto`, which detaches and briefly
  # holds maintenance.lock after the commit has returned. Tests that assert a
  # read-only operation leaves no lock behind would then flake on that
  # unrelated background writer. Seed the global config with maintenance off.
  # Keep it OUTSIDE tmp_path (a sibling dir from the factory): many tests use
  # their own tmp_path as the subject under test — measuring its size, snapshot
  # status, or agent-rule cleanup — so a config file placed inside tmp_path
  # would leak into those assertions.
  global_config = tmp_path_factory.mktemp("git-global") / "gitconfig"
  global_config.write_text("[maintenance]\n\tauto = false\n")
  monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
  monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
  repo_root = _Path(__file__).resolve().parents[2]
  monkeypatch.setenv(
    "GIT_CEILING_DIRECTORIES",
    os.pathsep.join((tempfile.gettempdir(), str(repo_root))),
  )


# What an agent may start itself; anything wider needs the runner's measurement.
_UNADMITTED_WORKERS = 2


def _refuse_unadmitted_workers(config) -> None:
  """Stop an agent's wide test run that bypassed ``scripts/wt-pytest.sh``.

  The runner sizes a run to the memory that is free. Called directly with 24
  workers, the suite filled an 8 GB container and stalled every chat
  (2026-12-24). Only agent runs carry the marker, so CI and a person's own
  machine are unaffected.
  """
  if hasattr(config, "workerinput") or os.environ.get("MOBIUS_TEST_ADMITTED") == "1":
    return
  workers = getattr(config.option, "numprocesses", None) or 0
  if os.environ.get("MOBIUS_RUN_MARKER") and workers > _UNADMITTED_WORKERS:
    raise pytest.UsageError(
      f"{workers} test workers may not fit in this container's memory. Run this"
      " checkout's scripts/wt-pytest.sh with the same arguments: it starts as"
      " many as fit."
    )


def pytest_configure(config):
  _refuse_unadmitted_workers(config)
  config.addinivalue_line(
    "markers",
    "real_in_process_restart: run the real restart_this_worker (its signals stubbed)",
  )


@pytest.fixture(scope="session", autouse=True)
def _test_schema():
  """Create model and migration-owned schemas once for the test process."""
  Base.metadata.drop_all(bind=engine)
  Base.metadata.create_all(bind=engine)
  # Tests do not enter FastAPI's production lifespan, which builds a new
  # database this way: the models, then what they do not declare.
  create_baseline_schema(engine)
  # An up-to-date install's ledger, so startup accepts this database.
  _ensure_migration_ledger(engine)
  with engine.begin() as connection:
    connection.exec_driver_sql(
      "INSERT INTO schema_migrations VALUES (?, CURRENT_TIMESTAMP)",
      [(version,) for version in sorted(
        FLOOR_MIGRATIONS | {version for version, _ in _SCHEMA_MIGRATIONS}
      )],
    )
  yield
  with engine.begin() as connection:
    connection.exec_driver_sql("DROP TABLE schema_migrations")
    connection.exec_driver_sql("DROP TABLE IF EXISTS chat_search_entries_fts")
    connection.exec_driver_sql("DROP TABLE IF EXISTS chat_search_entries")
  Base.metadata.drop_all(bind=engine)


@pytest.fixture(autouse=True)
def fresh_db():
  """Clears durable and in-memory state so tests don't leak into one another."""
  # A test that ran startup leaves its verdict, which can turn every API away.
  main_module._set_database_boot_state(None)
  # Reset to empty dicts — the module declares both as `dict[str, ...]`
  # and the routes do per-username lookups. Setting them to scalar 0
  # (the prior reset, written before auth was rate-limited per-user)
  # made `_ensure_login_tracking_maps` paper over the type mismatch on
  # every login. Cleaner to reset to the right type from the start.
  auth_module._login_failures = {}
  auth_module._login_cooldown_until = {}

  # Clear chat runtime state across tests. Includes the SDK
  # registries even though no current test populates them — once SDK
  # unit tests are added (see _003-tech-debt-and-test-gaps.md TG-2),
  # leaving these uncleared would cross-contaminate.
  from app import chat as chat_mod
  from app import broadcast as bc_mod
  from app import chat_queue as chat_queue_mod
  from app import questions as questions_mod
  from app import secure_inputs as secure_inputs_mod
  from app import restart_util as restart_util_mod
  from app.runner_registry import registry
  # ticket 033: pending-question registry lives in app.questions;
  # queue locks live in app.chat_queue. Reset both canonical homes.
  questions_mod._pending.clear()
  questions_mod._cancelled.clear()
  secure_inputs_mod._requests.clear()
  registry.reset_for_tests()
  # Reset the per-chat queue-lock registry so a lock held by a leaked
  # task from a prior test can't be returned to the next test's caller.
  chat_queue_mod.reset_for_tests()
  # Drop any cached skill text loaded by a prior test; the next caller
  # will re-read from disk. Using setattr in case the attribute is
  # declared lazily below the read-site.
  setattr(chat_mod, "_SKILL_TEXT_CACHE", None)
  chat_mod.draining = False
  chat_mod._fenced_for_restart.clear()
  chat_mod._stops_in_progress.clear()
  restart_util_mod._RESTART_ADMITTED = False
  chat_mod._clear_after_terminal_generation.clear()
  chat_mod._clear_after_terminal_status.clear()
  chat_mod._clear_after_terminal_broadcast.clear()
  chat_mod._park_handoffs.clear()
  chat_mod._stop_drain_takeovers.clear()
  chat_mod._next_limit_auto_resume_at = 0.0
  chat_mod._next_limit_ready_probe_at = 0.0
  bc_mod._broadcasts.clear() if hasattr(bc_mod, "_broadcasts") else None
  # Activity log: clear the per-process debounce cache and delete any
  # /data/logs/activity*.jsonl files written by an earlier test so a
  # later assertion on "the log contains exactly N lines" doesn't
  # inherit cruft. Tests that DON'T want activity-log noise can set
  # MOBIUS_ACTIVITY_LOG=off; we leave it on by default so the wiring
  # is exercised on every test that touches a write site. We sweep
  # both the active file and rotated archives — the cross-week read
  # tests write archive files directly, and a leftover archive would
  # show up in any later test's read_events() merged stream.
  from app import activity as activity_mod
  activity_mod._reset_for_tests()
  from app.routes import client_signal as client_signal_mod
  client_signal_mod._reset_for_tests()
  # As the running server does, keep one idle connection so the last session to
  # close does not checkpoint and delete the WAL. A test that ends a lifespan
  # closes it, so every test makes sure it is open.
  open_wal_anchor()
  # The single-writer chat-persistence actor is a process singleton the
  # FastAPI lifespan starts in production. TestClient(app) (no `with`)
  # doesn't run lifespan, and the C2 live write paths now route through
  # `get_writer()`, so start a fresh actor per test bound to the
  # recreated test DB. Restarting each test gives the actor a fresh
  # session that sees the just-created tables — its long-lived session
  # would otherwise hold a stale identity map across the drop/create.
  from app import chat_writer as chat_writer_mod
  chat_writer_mod.stop_writer(timeout=5)
  from app.database import SessionLocal as _WriterSession
  chat_writer_mod.start_writer(_WriterSession)
  # start_writer intentionally publishes before its worker opens and probes
  # the lazy SQLAlchemy session: production readiness must expose that window.
  # Tests, however, use this fixture as their documented healthy baseline and
  # some exercise consumer-only recovery seams directly. Wait for the boot
  # probe so those calls cannot race the writer thread over the same session.
  _writer = chat_writer_mod.get_writer()
  assert _writer._session_ready.wait(timeout=5), chat_writer_mod.writer_readiness()
  assert chat_writer_mod.writer_readiness() == (True, None)
  import glob as _glob
  import os as _os
  _logs_dir = _os.path.join(
    _os.environ.get("DATA_DIR", "/tmp"), "logs",
  )
  for _stale in _glob.glob(_os.path.join(_logs_dir, "activity*.jsonl")):
    try:
      _os.unlink(_stale)
    except OSError:
      pass

  # The DB is recreated per test, so app_id autoincrement restarts at 1
  # every test — but DATA_DIR is a single module-level tempdir that
  # persists across the whole run. Without wiping the storage trees, the
  # directory for app N accumulates files from every earlier test that
  # also got app_id N, so order-dependent listing assertions see a
  # sibling test's files (this is what made test_list_pagination pass in
  # isolation but fail in the full suite). Clear the per-app and shared
  # file trees so the filesystem matches the freshly-recreated DB. Provider
  # credentials are test fixtures too: several chat-run tests seed Claude auth,
  # and without clearing cli-auth a later provider-default test can inherit it.
  # Serial collection happened to hide that dependency; xdist correctly makes
  # function order nondeterministic within each worker.
  import shutil as _shutil
  _data_dir = _os.environ.get("DATA_DIR", "/tmp")
  # Content-addressed app bundles no longer overwrite app-<id>.js between
  # tests. Clear compiled too, otherwise the per-test id reset leaves the next
  # test seeing an earlier test's immutable artifact for the same numeric id.
  for _sub in ("apps", "app-schedules", "app-secrets", "app-runtime", "app-envs", "shared", "compiled", "cli-auth"):
    _shutil.rmtree(_os.path.join(_data_dir, _sub), ignore_errors=True)
  # "Let the agent change Möbius itself" starts as an existing instance's:
  # no record, so on (platform_edit_mode).
  from app import platform_edit_mode as _edit_mode
  _edit_mode.state_path().unlink(missing_ok=True)
  # Nor a release channel record, so it follows Main (platform_channel).
  _platform_channel.STATE_PATH.unlink(missing_ok=True)
  # The shared Möbius provider holds broker identity/balance reads briefly;
  # one test's linked account must not answer the next test's auth check.
  from app.providers import mobius_account_changed as _forget_mobius_reads
  _forget_mobius_reads()

  # Installed apps' model-provider declarations are projected into the
  # process-global provider registry, and that projection is read-throttled
  # for a second. The previous test's App rows are gone, so re-project from
  # the empty tables now and reopen the throttle; otherwise a test that runs
  # within a second of one that installed the identity app inherits its
  # Möbius provider as available.
  from app import providers as providers_mod
  from app.config import get_settings as _get_settings
  providers_mod.sync_app_model_providers(_get_settings().data_dir, force=True)
  providers_mod._app_provider_sync_at = 0.0
  # The refresh lock binds to the first loop that contends it; each test
  # runs its own loop.
  import asyncio as _asyncio
  providers_mod._app_provider_refresh_lock = _asyncio.Lock()

  yield
  from app import chat_writer as _cw
  _cw.stop_writer(timeout=5)
  # The model schema is immutable during the suite. Delete rows in dependency
  # order instead of dropping and rebuilding every table thousands of times.
  # The writer is already stopped, so no background transaction can race this
  # cleanup; the next test still gets a fresh actor and SQLAlchemy session.
  with engine.begin() as connection:
    # This disposable table is migration-owned rather than ORM-owned, so
    # Base.metadata cannot include it in the generic deletion pass. Deleting
    # search rows first also drives the SQLite external-content FTS triggers.
    connection.exec_driver_sql('DELETE FROM "chat_search_entries"')
    for table in reversed(Base.metadata.sorted_tables):
      connection.execute(table.delete())


@pytest.fixture
def client():
  """Returns a FastAPI TestClient."""
  return TestClient(app)


@pytest.fixture
def owner_token(client):
  """Creates an owner account (username 'test') and returns the JWT.

  Several tests create their own tokens via `auth.create_access_token`
  with `sub='test'`; keeping the username aligned avoids 401s on
  download endpoints that look up the owner by sub.
  """
  from app import setup_code

  r = client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "test",
    "password": "testpassword123",
  })
  assert r.status_code == 200, r.text
  # Setup starts a new install with the agent's edit mode off. Tests model an
  # existing instance, where it stays on unless a test turns it off;
  # test_platform_edit_mode proves the new-install default.
  from app import platform_edit_mode
  platform_edit_mode.state_path().unlink(missing_ok=True)
  return r.json()["access_token"]


@pytest.fixture
def auth(owner_token):
  """Authorization header for an owner-authenticated request."""
  return {"Authorization": f"Bearer {owner_token}"}


@pytest.fixture
def db():
  """A short-lived SQLAlchemy session for direct DB manipulation in tests.

  Uses the same engine as the app so writes here are visible to the
  TestClient and vice versa.
  """
  from app.database import SessionLocal
  s = SessionLocal()
  try:
    yield s
  finally:
    s.close()


@pytest.fixture
def chat(db, owner_token):
  """Create a send-ready empty chat with an explicit model selection.

  UUID4 is the production format (str(uuid.uuid4())); using it here
  keeps upload/generate endpoint tests valid after the chat_id format
  check landed in those routes. Production new chats deliberately start with
  no per-chat model; tests for that admission state clear this field.
  """
  import uuid
  from app import chat_writer
  c = chat_writer.create_chat(
    id=str(uuid.uuid4()),
    title="Test chat",
    messages=[],
    agent_settings_json={"model": "claude-opus-4-8"},
  )
  db.add(c)
  db.commit()
  db.refresh(c)
  return c


@pytest.fixture
def healthy_data_disk(monkeypatch):
  """A data disk with room to spare, whatever the host's real free space.

  Background transcript conversion pauses at the "constrained" disk tier, so
  a test that runs it must not depend on how full the test host is. A test of
  the floor itself replaces this stub with its own pressure.
  """
  from app import resource_pressure
  monkeypatch.setattr(resource_pressure, "resource_status",
                      lambda _dir=None, **_kw: {"pressure": {"disk": {"state": "normal"}}})


@pytest.fixture(autouse=True)
def no_real_in_process_restart(request, monkeypatch):
  """A test never restarts its own process.

  A real in-process restart arms a SIGKILL backstop for this pid; in a test it
  kills the worker tens of seconds later, failing whichever unrelated test is
  running then. A test that means to dispatch a restart replaces
  ``restart_util.restart_this_worker`` itself (which overrides this guard);
  test_restart_util.py and tests marked ``real_in_process_restart`` exercise
  the real one with its signals stubbed. Any other dispatch fails the test
  that made it.
  """
  if (request.node.path.name == "test_restart_util.py"
      or request.node.get_closest_marker("real_in_process_restart")):
    yield
    return
  from app import restart_util

  dispatched = []

  async def refuse(*_args, **_kwargs):
    dispatched.append(True)

  monkeypatch.setattr(restart_util, "restart_this_worker", refuse)
  yield
  if dispatched and restart_util.restart_this_worker is refuse:
    pytest.fail(
      "this test dispatched a real in-process restart; replace "
      "app.restart_util.restart_this_worker in the test"
    )


# ── Parallel shards ──────────────────────────────────────────────────────
# MOBIUS_TEST_SHARD=k/n runs one of n slices of the suite; CI runs the slices
# as parallel jobs and combines their coverage. Whole files are assigned,
# heaviest first, to the least-loaded slice by their recorded duration in
# shard_weights.json; a file without a record weighs the median. A full run
# with MOBIUS_TEST_RECORD_WEIGHTS=1 rewrites the record.
#
# When the run collects the whole test directory (CI's plain `pytest`), the
# slices are planned from the test files on disk and other slices' files are
# never imported: importing every module only to deselect four fifths of
# them cost each CI shard a minute. Any narrower run (named files or node
# ids, --ignore, --lf, --sw) or one whose discovery settings differ (-o, -c,
# or a config file that changes which files, classes or functions hold tests)
# still shards what it collected.
import collections as _collections
import json as _json
import statistics as _statistics

_SHARD_WEIGHTS = _Path(__file__).with_name("shard_weights.json")
_TESTS_DIR = _Path(__file__).parent
# pytest's stock discovery settings, which the plan's disk scan assumes: every
# file under tests/ matching python_files is collected and holds tests. A
# config file pytest finds by itself can change any of them, for example a
# python_functions that leaves most files without tests, and the
# post-collection assignment counts only files that hold collected tests.
_SUITE_DISCOVERY = {
  "python_files": ("test_*.py", "*_test.py"),
  "python_classes": ("Test",),
  "python_functions": ("test",),
  "norecursedirs": ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}"),
  "collect_imported_tests": True,
}
_SUITE_FILE_PATTERNS = _SUITE_DISCOVERY["python_files"]
_SHARD_PLAN = pytest.StashKey[dict]()
_recorded_weights: _collections.Counter = _collections.Counter()


def _test_file(nodeid):
  return nodeid.split("::", 1)[0]


def _requested_shard():
  spec = os.environ.get("MOBIUS_TEST_SHARD", "").strip()
  if not spec:
    return None
  try:
    index, total = (int(part) for part in spec.split("/"))
  except ValueError:
    index = total = 0
  if not 1 <= index <= total:
    raise pytest.UsageError(f"MOBIUS_TEST_SHARD must be k/n with 1 <= k <= n, not {spec!r}")
  return index, total


def _shard_owners(files, total):
  """Each test file's slice, 1..total."""
  weights = _json.loads(_SHARD_WEIGHTS.read_text()) if _SHARD_WEIGHTS.exists() else {}
  default = _statistics.median(weights.values()) if weights else 1.0
  loads = {slot: 0.0 for slot in range(1, total + 1)}
  owner = {}
  for path in sorted(files, key=lambda f: (-weights.get(f, default), f)):
    slot = min(loads, key=lambda s: (loads[s], s))
    owner[path] = slot
    loads[slot] += weights.get(path, default)
  return owner


def _discovery_setting(config, name):
  try:
    value = config.getini(name)
  except ValueError:  # a pytest too old to have the setting discovers as stock
    return _SUITE_DISCOVERY[name]
  return tuple(value) if isinstance(value, list) else value


def _collects_whole_suite(config):
  narrowing = ("ignore", "ignore_glob", "lf", "stepwise")
  # -o and -c can change what pytest discovers (python_files, norecursedirs,
  # python_classes, ...), which the disk scan cannot follow.
  discovery = ("override_ini", "inifilename")
  if any(config.getoption(name, None) for name in (*narrowing, *discovery)):
    return False
  if any(_discovery_setting(config, name) != stock for name, stock in _SUITE_DISCOVERY.items()):
    return False
  tests = _TESTS_DIR.resolve()
  return bool(config.args) and all(
    _Path(config.invocation_params.dir, arg).resolve() in (tests, tests.parent)
    for arg in config.args)


def _suite_test_files(root):
  """Every file plain `pytest` collects from the test directory, as node ids."""
  files = {path for pattern in _SUITE_FILE_PATTERNS for path in _TESTS_DIR.rglob(pattern)}
  return {path.relative_to(root).as_posix() for path in files}


def _shard_plan(config):
  """The whole suite's file -> slice map, or None to shard after collection."""
  if _SHARD_PLAN not in config.stash:
    shard = _requested_shard()
    plan = None
    if shard is not None and _collects_whole_suite(config) and _TESTS_DIR.is_relative_to(config.rootpath):
      plan = _shard_owners(_suite_test_files(config.rootpath), shard[1])
    config.stash[_SHARD_PLAN] = plan
  return config.stash[_SHARD_PLAN]


def pytest_ignore_collect(collection_path, config):
  plan = _shard_plan(config)
  if plan is None or not collection_path.is_relative_to(config.rootpath):
    return None
  slot = plan.get(collection_path.relative_to(config.rootpath).as_posix())
  if slot is not None and slot != _requested_shard()[0]:
    return True
  return None


def pytest_collection_modifyitems(config, items):
  shard = _requested_shard()
  if shard is None:
    return
  index, total = shard
  files = {_test_file(item.nodeid) for item in items}
  owner = _shard_plan(config)
  if owner is None:
    owner = _shard_owners(files, total)
  elif not files <= owner.keys():
    raise pytest.UsageError(
      "MOBIUS_TEST_SHARD plans slices from the test files under tests/; move "
      "these collected files there: " + ", ".join(sorted(files - owner.keys())))
  keep = [item for item in items if owner[_test_file(item.nodeid)] == index]
  if len(keep) != len(items):
    config.hook.pytest_deselected(
      items=[item for item in items if owner[_test_file(item.nodeid)] != index])
    items[:] = keep


def pytest_runtest_logreport(report):
  if os.environ.get("MOBIUS_TEST_RECORD_WEIGHTS") == "1":
    _recorded_weights[_test_file(report.nodeid)] += report.duration


def pytest_sessionfinish(session):
  # Only the controller sees every worker's reports.
  if os.environ.get("MOBIUS_TEST_RECORD_WEIGHTS") != "1" or hasattr(session.config, "workerinput"):
    return
  record = {path: round(seconds, 1) for path, seconds in sorted(_recorded_weights.items())}
  _SHARD_WEIGHTS.write_text(_json.dumps(record, indent=2) + "\n")


@pytest.fixture(autouse=True)
def _no_literal_data_writes():
  """Fail a test whose code wrote a literal /data path, even if it swallowed
  the PermissionError the guard raised (see tests/data_write_guard.py).
  Denials from import time or a lingering thread surface on the next test."""
  yield
  violations = _data_write_guard.take_violations()
  if violations:
    pytest.fail(
      "wrote the live /data volume instead of DATA_DIR: "
      + "; ".join(sorted(set(violations))[:10]),
      pytrace=False,
    )


@pytest.fixture(autouse=True)
def service_catalogue_snapshot(monkeypatch):
  """Tests start with known service metadata, never a real broker request.

  Discovery tests instantiate a fresh provider to exercise cold/offline paths.
  The fixture replaces the removed production static catalogue, not discovery.
  """
  import json
  from app import providers
  from app.mobius_catalogue import parse_catalogue
  provider = providers.MobiusProvider()
  declaration = parse_catalogue(json.loads(
    (Path(__file__).parent / "fixtures" / "mobius_catalogue.json").read_text()
  ))
  monkeypatch.setitem(providers.PROVIDERS, "mobius", provider)
  monkeypatch.setitem(providers.DEFAULT_MODELS, "mobius", declaration["default_model"])
  monkeypatch.setitem(providers.DEFAULT_BACKGROUND_MODELS, "mobius", declaration["default_model"])
  provider._publish_catalogue(declaration)
  yield
  providers._model_registry_cache.pop("mobius", None)


@pytest.fixture(autouse=True)
def _publication_target(monkeypatch):
  """No test asks GitHub where a new pull request goes: a fork, into ``main``, unless the test says otherwise."""
  from app import github_contribution_git
  from app.routes import github
  monkeypatch.setattr(
    github, "publication_target", lambda *_args: github_contribution_git.PublicationTarget(False, "main"))


@pytest.fixture(autouse=True)
def _published_tip(monkeypatch):
  """No test asks GitHub for a branch's tip: it is the checkout's own branch of that name, unless the test says otherwise."""
  from app import github_contribution_git
  monkeypatch.setattr(github_contribution_git, "published_tip", lambda repo, _upstream, branch: (
    github_contribution_git._git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip()))
