"""A slow disk save must delay its own request, never the whole server.

Saving waits for the disk (fsync), which took up to 440 ms on a busy volume.
Run on the event loop, every other request waited with it (2026-12-24).
"""

import asyncio
import threading

import pytest

from app.routes import connect as connect_routes, storage as storage_routes
from test_app_fixtures import create_local_app


@pytest.fixture(autouse=True)
def _fresh_pairing_limit():
  """Pairings made by other tests must not count towards the limit here."""
  connect_routes._pair_limiter.reset()
  yield
  connect_routes._pair_limiter.reset()


@pytest.fixture
def saves(monkeypatch):
  """Which saves ran, and whether each was made on an event loop."""
  made = []

  def record(module):
    real = module.atomic_write

    def save(path, *args, **kwargs):
      made.append((path.name, asyncio._get_running_loop() is not None))
      return real(path, *args, **kwargs)

    monkeypatch.setattr(module, "atomic_write", save)

  record(storage_routes)
  record(connect_routes)
  return made


def _paired(client, auth) -> tuple[str, dict[str, str]]:
  pairing = client.post("/api/connect/hosts", headers=auth, json={"name": "Laptop"}).json()
  paired = client.post("/api/connect/pair", json={"code": pairing["pairing_code"]}).json()
  return paired["host_id"], {"Authorization": f"Bearer {paired['token']}"}


def test_an_app_file_is_saved_off_the_event_loop(client, auth, saves):
  app_id = create_local_app(client, auth, name="Notes", description="")["id"]

  response = client.put(f"/api/storage/apps/{app_id}/notes.json", headers=auth, json={"a": 1})

  assert response.status_code == 204, response.text
  assert ("notes.json", False) in saves
  assert client.get(f"/api/storage/apps/{app_id}/notes.json", headers=auth).json() == {"a": 1}


def test_a_shared_file_is_saved_off_the_event_loop(client, auth, saves):
  response = client.put("/api/storage/shared/list.json", headers=auth, json=[1])

  assert response.status_code == 204, response.text
  assert ("list.json", False) in saves


def test_a_machine_checks_in_off_the_event_loop(client, auth, saves):
  host_id, runner = _paired(client, auth)
  saves.clear()

  # An unsupported runner is refused, after its details are saved.
  refused = client.get("/api/connect/stream?protocol=0&platform=Linux", headers=runner)

  assert refused.status_code == 426
  assert saves == [(f"{host_id}.json", False)]
  assert connect_routes._load_host(host_id)["platform"] == "Linux"


def test_an_old_runner_ends_no_work_of_a_runner_that_connected_while_it_saved(
  client, auth, monkeypatch,
):
  """Saving off the loop lets another runner of the same machine connect meanwhile."""
  host_id, runner = _paired(client, auth)
  lost = []
  real = connect_routes._update_host

  def save_while_another_connects(*args):
    connect_routes._channels[host_id] = connect_routes._Channel()
    return real(*args)

  monkeypatch.setattr(connect_routes, "_update_host", save_while_another_connects)
  monkeypatch.setattr(connect_routes, "_host_commands", lambda _host: {"c": lost.append(True)})
  try:
    refused = client.get("/api/connect/stream?protocol=0", headers=runner)
  finally:
    connect_routes._channels.pop(host_id, None)

  assert refused.status_code == 426
  assert lost == []


def _while_a_check_in_is_saving(host_id, monkeypatch, action):
  """Run ``action`` while a check-in has read the record but not yet saved it."""
  reading, finish = threading.Event(), threading.Event()
  real = connect_routes._save_host

  def slow_save(host):
    if threading.current_thread() is check_in:
      reading.set()
      assert finish.wait(10)
    real(host)

  monkeypatch.setattr(connect_routes, "_save_host", slow_save)
  check_in = threading.Thread(target=connect_routes._touch, args=(host_id,))
  other = threading.Thread(target=action)
  check_in.start()
  assert reading.wait(10)
  other.start()
  other.join(0.2)
  finish.set()
  check_in.join(10)
  other.join(10)
  assert not check_in.is_alive() and not other.is_alive()


def test_a_check_in_does_not_undo_a_change_made_while_it_saves(client, auth, monkeypatch):
  host_id, _runner = _paired(client, auth)

  _while_a_check_in_is_saving(
    host_id, monkeypatch,
    lambda: connect_routes._update_host(host_id, lambda host: host.update(name="Renamed")),
  )

  saved = connect_routes._load_host(host_id)
  assert saved["name"] == "Renamed"
  assert saved["last_seen"] is not None


def test_a_check_in_does_not_bring_back_a_removed_machine(client, auth, monkeypatch):
  host_id, _runner = _paired(client, auth)

  _while_a_check_in_is_saving(
    host_id, monkeypatch, lambda: connect_routes._forget_host(host_id),
  )

  assert connect_routes._load_host(host_id) is None
