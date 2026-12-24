"""The slow-request line says what the time went on, and planned waits stay out of it.

It used to read "Database connection checked out for 5692ms", which blamed the
database for whatever slowed the request (2026-12-24).
"""

import logging
import time

import pytest
from sqlalchemy import text

from app import app_tools, database, deps, models
from app.app_capabilities import contract_from_manifest
from app.database import SessionLocal, checked_out_connections
from app.deps import Principal


def _line(caplog) -> str:
  return next(
    record.getMessage() for record in reversed(caplog.records)
    if record.name == "app.database"
  )


def _slow_request(monkeypatch, caplog, work, *, pressures=None) -> str:
  monkeypatch.setattr(database, "CHECKOUT_WARN_SECONDS", 0.05)
  monkeypatch.setattr(
    database, "cgroup_pressure_avg10",
    lambda resource, share: (pressures or {}).get((resource, share)),
  )
  token = database.set_database_request_label("GET /items")
  try:
    with caplog.at_level(logging.WARNING, logger="app.database"):
      with database.engine.connect() as connection:
        work(connection)
  finally:
    database.reset_database_request_label(token)
  return _line(caplog)


def _query_ms(line: str) -> int:
  return int(line.split("its queries ran for ")[1].split("ms")[0])


def test_time_spent_outside_the_database_is_not_blamed_on_it(monkeypatch, caplog):
  def work(connection):
    connection.execute(text("SELECT 1"))
    time.sleep(0.1)

  line = _slow_request(monkeypatch, caplog, work, pressures={
    ("cpu", "some"): 97.0, ("cpu", "full"): 43.2, ("io", "some"): 23.0, ("memory", "some"): 0.0,
  })

  assert line.startswith("Slow request: GET /items held a database connection for ")
  assert _query_ms(line) < 50
  assert line.endswith(
    "container in the last 10s: no processor time 43%, waiting for disk 23%, waiting for memory 0%"
  )


def test_a_slow_query_is_named_as_the_cause(monkeypatch, caplog):
  def work(connection):
    connection.connection.driver_connection.create_function(
      "pause", 0, lambda: time.sleep(0.1) or 1,
    )
    connection.execute(text("SELECT pause()")).all()

  assert _query_ms(_slow_request(monkeypatch, caplog, work)) >= 90


def test_the_line_leaves_out_waits_the_kernel_does_not_report(monkeypatch, caplog):
  line = _slow_request(monkeypatch, caplog, lambda _connection: time.sleep(0.1))

  assert "container" not in line


def _pinned_session():
  session = SessionLocal()
  session.execute(text("SELECT 1"))
  return session


def test_waiting_on_another_machine_holds_no_connection():
  before = checked_out_connections()
  session = _pinned_session()
  try:
    deps.get_owner_or_app_with_connect_manage(
      principal=Principal(owner=models.Owner(username="test"), app_id=None, scope="owner"),
      db=session,
    )
    assert checked_out_connections() == before
  finally:
    session.close()


@pytest.mark.asyncio
async def test_a_running_app_tool_holds_no_connection(db, monkeypatch):
  tool = {
    "name": "search", "description": "Look something up.",
    "input_schema": {"type": "object", "properties": {}},
  }
  app = models.App(
    name="Memory", slug="memory", description="", jsx_source="", source_dir="/tmp/apps/memory",
    capability_contract=contract_from_manifest({
      "tools": [tool], "service": {"id": "memory", "entry": "service.py"},
    }),
  )
  db.add(app)
  db.commit()
  db.close()
  before = checked_out_connections()
  held = []

  async def service(*_args, **_kwargs):
    held.append(checked_out_connections() - before)
    return 200, {"ok": True}, {}, None

  monkeypatch.setattr(app_tools.app_services, "invoke_service", service)
  session = SessionLocal()
  try:
    [offered] = app_tools.live_app_tools(session)
    result = await app_tools.call_app_tool(
      session, models.Owner(username="test"), exposed_name=offered.exposed_name,
      arguments={}, moment={}, actor={},
    )
  finally:
    session.close()

  assert result == ({"ok": True}, False)
  assert held == [0]
