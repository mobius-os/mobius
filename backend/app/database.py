"""Database engine and session configuration.

Served from the editable platform checkout. main.py imports this at module load
to set up the engine and migrations; if a local edit breaks it, normal boot
falls back to the baked platform while preserving the checkout for operator
repair. For ad-hoc DB queries use raw stdlib `sqlite3` instead of changing
this module.
"""

import logging
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar, Token
from functools import wraps
from pathlib import Path

import anyio
from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import NullPool

from app import sqlite_policy, stall_recorder
from app.config import get_settings
from app.memory_observability import cgroup_pressure_avg10


_log = logging.getLogger(__name__)
sqlite_policy.install_adapters()
_request_label: ContextVar[str | Callable[[], str]] = ContextVar(
  "mobius_database_request_label", default="background",
)
# How long a connection may be held before it counts as long; the stall log
# uses the same measure for a request that has not started responding.
CHECKOUT_WARN_SECONDS = float(os.environ.get("DB_CHECKOUT_WARN_SECONDS", "2"))
_pool_metrics_lock = threading.Lock()
_pool_metrics = {
  "checked_out": 0,
  "checkouts": 0,
  "long_checkouts": 0,
  "max_checkout_ms": 0,
  "last_long_checkout": None,
}


def _assert_test_database_isolated() -> None:
  """Refuse to construct an application engine in an unmarked test process.

  Pytest imports a test module before it registers a module-level
  ``pytest_plugins`` declaration. An out-of-tree probe can therefore import
  ``app.database`` while it still inherits the live service environment, then
  load the normal fixtures whose schema reset drops production tables. Every
  supported test entrypoint marks its database as disposable before Python
  starts; anything else must fail before SQLAlchemy creates an engine.
  """
  running_tests = (
    os.environ.get("MOBIUS_TEST_RUNTIME") == "1"
    or "pytest" in sys.modules
    or any("pytest" in Path(arg).name for arg in sys.argv[:2])
  )
  if (
    running_tests
    and os.environ.get("MOBIUS_TEST_DATABASE_ISOLATED") != "1"
  ):
    raise RuntimeError(
      "Refusing to create a database engine in an unisolated test process. "
      "Use scripts/wt-pytest.sh or the disposable test Compose service."
    )


def set_database_request_label(label: str | Callable[[], str]) -> Token:
  """Name the work holding connections; a callable is resolved only when a
  hold turns out long."""
  return _request_label.set(label)


def reset_database_request_label(token: Token) -> None:
  _request_label.reset(token)


class IntegerOutOfRange(ValueError):
  """A bound integer (usually an id from a URL) exceeds the database range."""


def _container_waits() -> str:
  """What held this container up in the last ten seconds, for the log line.

  Processor counts only time when nothing here could run, as when the CPU
  quota is spent: busy background work always has some task waiting its turn,
  which slows no request.
  """
  waits = [
    f"{name} {pressure:.0f}%"
    for name, resource, share in (
      ("no processor time", "cpu", "full"),
      ("waiting for disk", "io", "some"),
      ("waiting for memory", "memory", "some"),
    )
    if (pressure := cgroup_pressure_avg10(resource, share)) is not None
  ]
  return f"; container in the last 10s: {', '.join(waits)}" if waits else ""


# SQLAlchemy reports only the start of a statement. SQLite produces most rows
# while they are fetched, waits for the disk when it commits, and can spend its
# whole lock wait on a statement that then fails, so all of those are timed.
def _timed(method: Callable) -> Callable:
  @wraps(method)
  def call(target, *args, **kwargs):
    started = time.monotonic()
    try:
      return method(target, *args, **kwargs)
    finally:
      connection = getattr(target, "connection", target)
      connection.busy_seconds += time.monotonic() - started

  return call


class TimedCursor(sqlite3.Cursor):
  execute = _timed(sqlite3.Cursor.execute)
  executemany = _timed(sqlite3.Cursor.executemany)
  executescript = _timed(sqlite3.Cursor.executescript)
  fetchone = _timed(sqlite3.Cursor.fetchone)
  fetchmany = _timed(sqlite3.Cursor.fetchmany)
  fetchall = _timed(sqlite3.Cursor.fetchall)
  __next__ = _timed(sqlite3.Cursor.__next__)


class TimedConnection(sqlite3.Connection):
  """Pass as ``sqlite3.connect(factory=...)``; reset ``busy_seconds`` to reuse."""

  busy_seconds = 0.0
  commit = _timed(sqlite3.Connection.commit)
  rollback = _timed(sqlite3.Connection.rollback)

  def cursor(self, factory: type[sqlite3.Cursor] = TimedCursor) -> sqlite3.Cursor:
    return super().cursor(factory)


def _query_time(dbapi_conn) -> str:
  """How long the database worked during a hold, when the driver measures it."""
  if not isinstance(dbapi_conn, TimedConnection):
    return ""
  return f"; its queries ran for {round(dbapi_conn.busy_seconds * 1000)}ms"


def _make_engine():
  """Creates the SQLAlchemy engine, ensuring the DB directory exists."""
  _assert_test_database_isolated()
  settings = get_settings()
  is_sqlite = settings.database_url.startswith("sqlite")
  if settings.database_url.startswith("sqlite:////"):
    db_path = Path(settings.database_url.replace("sqlite:////", "/"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
  connect_args = (
    {"check_same_thread": False, "factory": TimedConnection} if is_sqlite else {}
  )
  # Pool hardening for Postgres (Railway et al.). Defaults (QueuePool
  # 5 + 10 overflow) stay, but pre_ping validates a connection before
  # handing it out — Railway silently drops idle Postgres connections,
  # and without this the first query on a stale one raises instead of
  # transparently reconnecting. pool_recycle caps connection age below
  # any server-side idle timeout. Omitted for SQLite, whose pool is
  # process-local and never sees these failure modes.
  # SQLite uses NullPool so temporarily-held request sessions cannot exhaust
  # an artificial QueuePool ceiling. Postgres retains bounded QueuePool reuse.
  pool_kwargs = (
    {"poolclass": NullPool}
    if is_sqlite
    else {"pool_pre_ping": True, "pool_recycle": 1800}
  )
  eng = create_engine(
    settings.database_url, connect_args=connect_args, **pool_kwargs
  )

  @event.listens_for(eng, "checkout")
  def _track_checkout(_dbapi_conn, connection_record, _connection_proxy):
    label = _request_label.get()
    connection_record.info["mobius_checkout"] = (time.monotonic(), label)
    if isinstance(_dbapi_conn, TimedConnection):
      _dbapi_conn.busy_seconds = 0.0
    with _pool_metrics_lock:
      _pool_metrics["checked_out"] += 1
      _pool_metrics["checkouts"] += 1

  @event.listens_for(eng, "checkin")
  def _track_checkin(_dbapi_conn, connection_record):
    started = connection_record.info.pop("mobius_checkout", None)
    if not started:
      return
    started_at, label = started
    elapsed_ms = max(0, round((time.monotonic() - started_at) * 1000))
    is_long = elapsed_ms >= round(CHECKOUT_WARN_SECONDS * 1000)
    if is_long and callable(label):
      label = label()
    with _pool_metrics_lock:
      _pool_metrics["checked_out"] = max(0, _pool_metrics["checked_out"] - 1)
      _pool_metrics["max_checkout_ms"] = max(
        _pool_metrics["max_checkout_ms"], elapsed_ms,
      )
      if is_long:
        _pool_metrics["long_checkouts"] += 1
        _pool_metrics["last_long_checkout"] = {
          "request": label,
          "duration_ms": elapsed_ms,
        }
    if is_long:
      # The hold is the request's own duration, whatever slowed it: query
      # time and the container's waits say whether the database was at fault.
      _log.warning(
        "Slow request: %s held a database connection for %dms%s%s",
        label,
        elapsed_ms,
        _query_time(_dbapi_conn),
        _container_waits(),
      )
      stall_recorder.note_db_hold(label, elapsed_ms)

  @event.listens_for(eng, "handle_error")
  def _reject_out_of_range_integer(context):
    # sqlite3 refuses to bind an int outside 64 bits with a bare OverflowError
    # (e.g. GET /api/apps/99999999999999999999). No row can carry such a
    # value, so report it as invalid input instead of an internal error.
    if isinstance(context.original_exception, OverflowError):
      raise IntegerOutOfRange(
        "A number in this request is too large.",
      ) from context.original_exception

  if is_sqlite:
    # NullPool opens a fresh connection per session, so this runs constantly
    # under load. The policy itself lives in sqlite_policy so the standalone
    # scripts writing this same database apply it identically.
    @event.listens_for(eng, "connect")
    def _set_sqlite_pragmas(dbapi_conn, _record):
      cur = dbapi_conn.cursor()
      for pragma in sqlite_policy.connection_pragmas():
        cur.execute(pragma)
      cur.close()
  return eng


engine = _make_engine()


def _main_database_file() -> str | None:
  """The active engine's SQLite filename when it is an ordinary absolute path.

  Opening a connection to ask SQLite for its filename could checkpoint WAL when
  that last connection closes, so URI, relative and in-memory configurations
  have no file to give.
  """
  if engine.dialect.name != "sqlite":
    return None
  filename = engine.url.database
  if (
    not filename
    or engine.url.query.get("uri")
    or not Path(filename).is_absolute()
  ):
    return None
  return filename


def reclaim_database_file_cache() -> dict | None:
  """Advise away clean pages of the main SQLite file.

  Migrations and startup reconciliation read much of the database once, and an
  occasional scan reads more; on hosts that charge page cache to the container
  those clean pages stay billable long after. Called once after a healthy boot
  and by the periodic cache pass after a long idle stretch, or sooner when a
  scan has left more cached than ``database_file_cache_bytes`` says is worth
  keeping; never from the pool or per request: the pages a busy instance reads
  again are worth keeping. Only the main file qualifies: WAL/SHM files,
  attached databases and SQLite's own page-cache settings stay untouched.
  """
  filename = _main_database_file()
  if filename is None:
    return None
  from app.file_cache import reclaim_file_cache

  return reclaim_file_cache([filename])


def database_file_cache_bytes() -> int | None:
  """How much of the main SQLite file the page cache holds, or ``None``."""
  filename = _main_database_file()
  if filename is None:
    return None
  from app.file_cache import resident_bytes

  return resident_bytes(filename)


_wal_anchor = None


def sqlite_database_path() -> str | None:
  """The live database's file, or None when it is not a plain SQLite file."""
  filename = engine.url.database
  if (
    engine.dialect.name != "sqlite"
    or not filename or filename == ":memory:" or engine.url.query.get("uri")
  ):
    return None
  return filename


def open_wal_anchor() -> bool:
  """Hold one idle SQLite connection for the server's lifetime.

  The engine uses NullPool, so every session closes its connection. When the
  last connection to a WAL database closes, SQLite checkpoints the log,
  fsyncs, and deletes the -wal/-shm files; the next connection recreates
  them. Under Möbius's mostly-serial traffic that happened on nearly every
  transaction (measured on /data: ~6 ms per small write transaction versus
  ~2 ms with another connection open). An idle anchor keeps the log alive
  across sessions. It never opens a transaction, so it never pins a read
  snapshot; automatic checkpoints and journal_size_limit still bound the
  log's size. It is opened after startup's schema work and is not part of
  the pool, so pool metrics and NullPool's no-ceiling property are unchanged.
  Idempotent; returns whether an anchor is held.
  """
  global _wal_anchor
  if _wal_anchor is not None:
    return True
  filename = sqlite_database_path()
  if filename is None:
    return False
  import sqlite3
  try:
    conn = sqlite3.connect(filename, check_same_thread=False)
    for pragma in sqlite_policy.connection_pragmas():
      conn.execute(pragma).close()
  except sqlite3.Error:
    _log.warning("WAL anchor connection could not be opened", exc_info=True)
    return False
  _wal_anchor = conn
  return True


def close_wal_anchor() -> None:
  global _wal_anchor
  conn, _wal_anchor = _wal_anchor, None
  if conn is not None:
    try:
      conn.close()
    except Exception:
      _log.warning("WAL anchor connection did not close cleanly", exc_info=True)


def checked_out_connections() -> int:
  """Return live DB checkouts without depending on a concrete pool class."""
  with _pool_metrics_lock:
    return _pool_metrics["checked_out"]


SessionLocal = sessionmaker(
  autocommit=False, autoflush=False, bind=engine
)


def database_pool_snapshot() -> dict:
  """Owner-safe pool pressure and checkout-lifetime diagnostics."""
  pool = engine.pool

  def call_metric(name: str):
    method = getattr(pool, name, None)
    if not callable(method):
      return None
    try:
      return int(method())
    except (TypeError, ValueError):
      return None

  with _pool_metrics_lock:
    tracked_checked_out = _pool_metrics["checked_out"]
    lifetime = {
      "checkouts": _pool_metrics["checkouts"],
      "long_checkouts": _pool_metrics["long_checkouts"],
      "max_checkout_ms": _pool_metrics["max_checkout_ms"],
      "last_long_checkout": _pool_metrics["last_long_checkout"],
    }
  pool_checked_out = call_metric("checkedout")
  current = {
    # NullPool deliberately exposes no checkedout() method. The event-backed
    # counter is the authoritative cross-pool value in that case.
    "checked_out": (
      tracked_checked_out if pool_checked_out is None else pool_checked_out
    ),
    "checked_in": call_metric("checkedin"),
    "size": call_metric("size"),
    "overflow": call_metric("overflow"),
  }
  return {
    "type": type(pool).__name__,
    "current": {key: value for key, value in current.items() if value is not None},
    "lifetime": lifetime,
  }


class Base(DeclarativeBase):
  pass


async def get_db():
  """Yields a database session and closes it after the request.

  The close is shielded so a cancelled request (a client that disconnected)
  still returns its connection at once. FastAPI exits a sync generator
  dependency through a worker-thread hop that a pending cancellation skips,
  which left the session open until garbage collection. Opening and closing
  both stay in worker threads, off the event loop. The close has its own
  limiter, as FastAPI's own dependency exit does: on the shared pool it could
  wait behind threads that are themselves waiting for the connection it is
  about to return.
  """
  db = await anyio.to_thread.run_sync(SessionLocal)
  try:
    yield db
  finally:
    with anyio.CancelScope(shield=True):
      await anyio.to_thread.run_sync(db.close, limiter=anyio.CapacityLimiter(1))
