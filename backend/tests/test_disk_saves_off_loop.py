"""A slow disk save must delay its own request, never the whole server.

Saving waits for the disk (fsync), which took up to 440 ms on a busy volume.
Run on the event loop, every other request waited with it (2026-12-24).
"""

import asyncio
import threading

import pytest
from fastapi import HTTPException, Request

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


def _stream_request(runner: dict[str, str], query: str) -> Request:
  return Request({
    "type": "http", "method": "GET", "path": "/api/connect/stream",
    "query_string": query.encode(),
    "headers": [(b"authorization", runner["Authorization"].encode())],
  })


def _after_each_save(monkeypatch, then):
  """Run ``then`` after a stream's save has landed, before the stream resumes."""
  real = connect_routes.run_settled

  async def save(*args):
    saved = await real(*args)
    await then()
    return saved

  monkeypatch.setattr(connect_routes, "run_settled", save)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["current", "outdated"])
async def test_the_record_describes_the_current_runner_when_an_old_one_overlaps(
  client, auth, monkeypatch, first,
):
  host_id, runner = _paired(client, auth)
  protocol = connect_routes._RUNNER_PROTOCOL_VERSION
  requests = {
    "current": _stream_request(runner, f"protocol={protocol}&platform=Linux"),
    "outdated": _stream_request(runner, "protocol=0&platform=OldOS"),
  }
  saving = asyncio.Event()

  async def hold():
    saving.set()
    await asyncio.sleep(0.05)

  _after_each_save(monkeypatch, hold)
  arrivals = {first: asyncio.create_task(connect_routes.stream(requests[first]))}
  await saving.wait()
  second = next(name for name in requests if name != first)
  arrivals[second] = asyncio.create_task(connect_routes.stream(requests[second]))
  await asyncio.wait(arrivals.values())

  try:
    assert arrivals["outdated"].exception().status_code == 426
    assert arrivals["current"].exception() is None
    assert host_id in connect_routes._channels
    saved = connect_routes._load_host(host_id)
    assert (saved["runner_protocol"], saved["platform"]) == (protocol, "Linux")
  finally:
    connect_routes._channels.pop(host_id, None)


@pytest.mark.asyncio
async def test_a_machine_removed_while_it_checks_in_gets_no_channel(
  client, auth, monkeypatch,
):
  host_id, runner = _paired(client, auth)
  protocol = connect_routes._RUNNER_PROTOCOL_VERSION

  async def remove():
    connect_routes._forget_host(host_id)

  _after_each_save(monkeypatch, remove)
  with pytest.raises(HTTPException) as refused:
    await connect_routes.stream(_stream_request(runner, f"protocol={protocol}"))

  assert refused.value.status_code == 401
  assert host_id not in connect_routes._channels


def _rename(host_id):
  connect_routes._update_host(host_id, lambda host: host.update(name="Renamed"))


def _while_a_save_is_in_progress(monkeypatch, save, action):
  """Run ``action`` while ``save`` has read the record but not yet written it."""
  reading, finish = threading.Event(), threading.Event()
  real = connect_routes._save_host

  def slow_save(host):
    if threading.current_thread() is saver:
      reading.set()
      assert finish.wait(10)
    real(host)

  monkeypatch.setattr(connect_routes, "_save_host", slow_save)
  saver = threading.Thread(target=save)
  other = threading.Thread(target=action)
  saver.start()
  assert reading.wait(10)
  other.start()
  other.join(0.2)
  finish.set()
  saver.join(10)
  other.join(10)
  assert not saver.is_alive() and not other.is_alive()


def test_a_check_in_does_not_undo_a_change_made_while_it_saves(client, auth, monkeypatch):
  host_id, _runner = _paired(client, auth)

  _while_a_save_is_in_progress(
    monkeypatch, lambda: connect_routes._touch(host_id), lambda: _rename(host_id),
  )

  saved = connect_routes._load_host(host_id)
  assert saved["name"] == "Renamed"
  assert saved["last_seen"] is not None


def test_a_check_in_does_not_bring_back_a_removed_machine(client, auth, monkeypatch):
  host_id, _runner = _paired(client, auth)

  _while_a_save_is_in_progress(
    monkeypatch,
    lambda: connect_routes._touch(host_id),
    lambda: connect_routes._forget_host(host_id),
  )

  assert connect_routes._load_host(host_id) is None


def _unpaired(client, auth) -> dict:
  return client.post("/api/connect/hosts", headers=auth, json={"name": "Laptop"}).json()


def test_pairing_during_a_rename_keeps_the_token(client, auth, monkeypatch):
  pairing = _unpaired(client, auth)
  answers = []

  _while_a_save_is_in_progress(
    monkeypatch,
    lambda: _rename(pairing["id"]),
    lambda: answers.append(
      client.post("/api/connect/pair", json={"code": pairing["pairing_code"]}),
    ),
  )

  saved = connect_routes._load_host(pairing["id"])
  assert saved["token_sha256"] == connect_routes._hash(answers[0].json()["token"])
  assert (saved["pairing_code"], saved["name"]) == (None, "Renamed")


def test_replacing_a_code_during_a_rename_keeps_the_new_code(client, auth, monkeypatch):
  pairing = _unpaired(client, auth)
  answers = []

  _while_a_save_is_in_progress(
    monkeypatch,
    lambda: _rename(pairing["id"]),
    lambda: answers.append(
      client.post(f"/api/connect/hosts/{pairing['id']}/pairing", headers=auth),
    ),
  )

  new_code = answers[0].json()["pairing_code"]
  saved = connect_routes._load_host(pairing["id"])
  assert new_code != pairing["pairing_code"]
  assert (saved["pairing_code"], saved["name"]) == (new_code, "Renamed")
