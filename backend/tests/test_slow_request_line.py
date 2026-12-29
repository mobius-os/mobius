"""The slow-request line says what the time went on, and planned waits stay out of it.

It used to read "Database connection checked out for 5692ms", which blamed the
database for whatever slowed the request (2026-12-24).
"""

import logging
import sqlite3
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app import app_tools, connect_outbound, database, models
from app.app_capabilities import contract_from_manifest
from app.deps import Principal
from app.database import SessionLocal, checked_out_connections
from app.routes import connect as connect_routes, connect_offers


@pytest.fixture(autouse=True)
def _fresh_pairing_limit():
  """Pairings made by other tests must not count towards the limit here."""
  connect_routes._pair_limiter.reset()
  yield
  connect_routes._pair_limiter.reset()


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


def test_reading_rows_counts_as_query_time(monkeypatch, caplog):
  def work(connection):
    connection.connection.driver_connection.create_function(
      "pause", 1, lambda row: time.sleep(0.01) or row,
    )
    connection.execute(text(
      "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 10) "
      "SELECT pause(i) FROM n"
    )).all()

  assert _query_ms(_slow_request(monkeypatch, caplog, work)) >= 90


def test_a_slow_commit_counts_as_query_time(monkeypatch, caplog):
  def work(connection):
    connection.execute(text("SELECT 1"))
    # SQLite traces the COMMIT it runs, so this is time spent inside commit().
    connection.connection.driver_connection.set_trace_callback(
      lambda statement: statement == "COMMIT" and time.sleep(0.1),
    )
    connection.exec_driver_sql("BEGIN")
    connection.commit()

  assert _query_ms(_slow_request(monkeypatch, caplog, work)) >= 90


def test_waiting_for_a_lock_that_never_comes_counts_as_query_time(monkeypatch, caplog):
  def work(connection):
    holder = sqlite3.connect(database.engine.url.database)
    holder.execute("BEGIN IMMEDIATE")
    try:
      connection.exec_driver_sql("PRAGMA busy_timeout=100")
      with pytest.raises(OperationalError, match="locked"):
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    finally:
      holder.close()

  assert _query_ms(_slow_request(monkeypatch, caplog, work)) >= 90


def test_the_line_leaves_out_waits_the_kernel_does_not_report(monkeypatch, caplog):
  line = _slow_request(monkeypatch, caplog, lambda _connection: time.sleep(0.1))

  assert "container" not in line


@pytest.mark.parametrize("method, path, body", [
  pytest.param("POST", "/hosts/{host}/exec", {"cmd": "true"}, id="run-a-command"),
  pytest.param(
    "GET", "/hosts/{host}/commands/waited/output?wait=0.2", None, id="read-output",
  ),
  pytest.param("DELETE", "/hosts/{host}", None, id="remove-a-machine"),
  pytest.param(
    "POST", "/outbound", {"label": "Peer", "command": "pair"}, id="share-access",
  ),
  pytest.param("DELETE", "/outbound/o_peer", None, id="revoke-access"),
  pytest.param("POST", "/offers/received/o1/accept", None, id="accept-an-offer"),
  pytest.param("DELETE", "/offers/sent/o1", None, id="withdraw-an-offer"),
])
def test_waiting_on_another_machine_holds_no_connection(
  client, auth, monkeypatch, method, path, body,
):
  host_id = None
  if "{host}" in path:
    pairing = client.post("/api/connect/hosts", headers=auth, json={"name": "Laptop"}).json()
    host_id = client.post(
      "/api/connect/pair", json={"code": pairing["pairing_code"]},
    ).json()["host_id"]
    monkeypatch.setitem(connect_routes._channels, host_id, connect_routes._Channel())
  before = checked_out_connections()
  held = []

  def waits(answer):
    async def wait(*_args, **_kwargs):
      held.append(checked_out_connections() - before)
      return answer
    return wait

  async def command_ends(command, _timeout):
    held.append(checked_out_connections() - before)
    command.finish({"exit_code": 0})

  monkeypatch.setattr(connect_routes._ActiveCommand, "wait_for_change", command_ends)
  monkeypatch.setattr(connect_routes, "_ask_runner_to_disconnect", waits("removed"))
  monkeypatch.setattr(connect_outbound, "create_profile", waits({}))
  monkeypatch.setattr(connect_outbound, "revoke_profile", waits(True))
  monkeypatch.setattr(connect_outbound, "profile_status", lambda _profile: "active")
  monkeypatch.setattr(connect_offers, "_load", lambda *_args: {
    "status": "redeeming", "profile_id": "o_peer",
  })
  monkeypatch.setattr(connect_offers, "_delete", lambda *_args: None)
  monkeypatch.setattr(connect_offers, "_accept", waits({}))
  if "waited" in path:
    connect_routes._host_commands(host_id)["waited"] = connect_routes._ActiveCommand("waited", 5)

  response = client.request(
    method, f"/api/connect{path.format(host=host_id)}", headers=auth, json=body,
  )

  assert response.status_code == 200, response.text
  assert held and set(held) == {0}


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
      session, Principal(owner=models.Owner(username="test"), app_id=None), exposed_name=offered.exposed_name,
      arguments={}, moment={}, actor={},
    )
  finally:
    session.close()

  assert result == ({"ok": True}, False)
  assert held == [0]
