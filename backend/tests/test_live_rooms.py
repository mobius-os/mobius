"""Live rooms: who may join which room, what reaches whom, and the limits.

Socket tests run the real application stack and real tokens: the owner's
frame token comes from ``/api/auth/app-token`` and a guest's from the
published page, exactly as the browser gets them. The hub tests exercise
admission and delivery directly, with grants as the route would issue them.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import anyio
import anyio.from_thread
import pytest
from starlette.websockets import WebSocketDisconnect

from app import auth as token_auth, live_rooms, models
from app.database import SessionLocal
from app.live_rooms import (
  CLOSE_BAD_REQUEST,
  CLOSE_BUSY,
  CLOSE_FULL,
  CLOSE_NO_HOST,
  CLOSE_PRIVATE,
  CLOSE_TOO_LARGE,
  CLOSE_UNAUTHORIZED,
  GUEST,
  OWNER,
  Grant,
  Hub,
  LiveRefusal,
)
from app.routes import live_rooms as route
from test_app_fixtures import create_local_app, public_host_config


_OPEN: list = []


@pytest.fixture
def live(client):
  """The real app with one event loop shared by every socket, as in
  production, and an empty hub. The app's lifespan is not started."""
  live_rooms.hub.rooms.clear()
  live_rooms.hub.counts.clear()
  with anyio.from_thread.start_blocking_portal() as portal:
    client.portal = portal
    try:
      yield client
    finally:
      while _OPEN:
        _leave(_OPEN[-1])
      client.portal = None
  assert not live_rooms.hub.rooms and not live_rooms.hub.counts


def _app(client, auth, name="Live test", *, publish=True):
  app = create_local_app(client, auth, name=name)
  if publish:
    assert client.put(f"/api/apps/{app['id']}/hosted-publication", headers=auth).status_code == 200
  return app


def _frame_token(client, auth, app_id):
  response = client.post("/api/auth/app-token", headers=auth, json={"app_id": app_id})
  assert response.status_code == 200, response.text
  return response.json()["token"]


def _guest_token(client, app):
  return public_host_config(client.get(f"/{app['slug']}").text)["token"]


def _connect(client, app_id, room, token, **hello):
  ws = client.websocket_connect(f"/api/apps/{app_id}/live/{room}")
  socket = ws.__enter__()
  socket.send_text(json.dumps({"t": "hello", "token": token, **hello}))
  socket._live_cm = ws
  _OPEN.append(socket)
  return socket


def _leave(socket):
  _OPEN.remove(socket)
  socket._live_cm.__exit__(None, None, None)


def _recv(socket, timeout: float = 5.0) -> dict:
  """``receive_json`` with a deadline, so a regression fails instead of
  hanging. Reads the test session's queue (Starlette internals)."""
  async def within():
    with anyio.fail_after(timeout):
      return await socket._send_rx.receive()
  message = socket.portal.call(within)
  socket._raise_on_close(message)
  return json.loads(message["text"])


def _handshake_refusal(client, url, **kwargs) -> int | None:
  """The close code that refused the handshake, or None if it was accepted."""
  ws = client.websocket_connect(url, **kwargs)
  try:
    socket = ws.__enter__()
  except WebSocketDisconnect as refused:
    return refused.code
  socket._live_cm = ws
  _OPEN.append(socket)
  return None


def _closed_with(socket) -> int:
  """Read until the server closes the socket; its close code."""
  with pytest.raises(WebSocketDisconnect) as closed:
    while True:
      _recv(socket)
  if hasattr(socket, "_live_cm"):
    _leave(socket)
  return closed.value.code


def _next(socket, kind):
  while True:
    frame = _recv(socket)
    if frame["t"] == kind:
      return frame


# -- who may join -------------------------------------------------------------


def test_owner_frames_share_a_private_room_with_server_asserted_roles(live, auth):
  app = _app(live, auth, publish=False)
  token = _frame_token(live, auth, app["id"])
  a = _connect(live, app["id"], "sync", token, name="Phone", role="guest")
  welcome = _recv(a)
  assert welcome["t"] == "welcome" and welcome["public"] is False
  assert welcome["you"]["role"] == OWNER  # a client cannot claim a role
  b = _connect(live, app["id"], "sync", token, name="Laptop")
  assert [(m["name"], m["role"]) for m in _recv(b)["members"]] == [
    ("Phone", OWNER), ("Laptop", OWNER),
  ]
  assert [m["name"] for m in _next(a, "presence")["members"]] == ["Phone", "Laptop"]
  a.send_json({"t": "send", "data": {"x": "é"}})
  assert _recv(b) == {"t": "msg", "from": welcome["you"]["id"], "role": OWNER, "data": {"x": "é"}}
  _leave(b)
  assert [m["name"] for m in _next(a, "presence")["members"]] == ["Phone"]
  _leave(a)


def test_a_guest_never_reaches_a_private_room(live, auth):
  app = _app(live, auth)
  owner = _connect(live, app["id"], "sync", _frame_token(live, auth, app["id"]))
  _recv(owner)
  guest = _connect(live, app["id"], "sync", _guest_token(live, app))
  assert _closed_with(guest) == CLOSE_PRIVATE
  _leave(owner)


def test_a_guest_joins_only_a_public_room_the_owner_hosts(live, auth):
  app = _app(live, auth)
  guest_token = _guest_token(live, app)
  early = _connect(live, app["id"], "lobby", guest_token, public=True)
  assert _closed_with(early) == CLOSE_NO_HOST  # guests cannot create or squat rooms
  owner_token = _frame_token(live, auth, app["id"])
  private = _connect(live, app["id"], "lobby", owner_token)
  _recv(private)
  host = _connect(live, app["id"], "lobby", owner_token, public=True, max=3)
  assert _recv(host)["max"] == 3
  guest = _connect(live, app["id"], "lobby", guest_token, public=True, name="Friend", max=16)
  welcome = _recv(guest)
  assert welcome["max"] == 3  # only the hosting owner sizes the room
  assert [m["role"] for m in welcome["members"]] == [OWNER, GUEST]
  # The private room of the same name is a different room.
  private.send_json({"t": "send", "data": "owner only"})
  host.send_json({"t": "send", "data": "hello guests"})
  assert _recv(guest)["data"] == "hello guests"
  guest.send_json({"t": "send", "data": "hi"})
  assert _next(host, "msg") == {"t": "msg", "from": welcome["you"]["id"], "role": GUEST, "data": "hi"}
  for socket in (guest, host, private):
    _leave(socket)


def test_the_last_owner_leaving_a_public_room_closes_its_guests(live, auth):
  app = _app(live, auth)
  host = _connect(live, app["id"], "lobby", _frame_token(live, auth, app["id"]), public=True)
  _recv(host)
  guest = _connect(live, app["id"], "lobby", _guest_token(live, app), public=True)
  _recv(guest)
  _leave(host)
  assert _closed_with(guest) == CLOSE_NO_HOST
  assert not live_rooms.hub.rooms


@pytest.mark.parametrize("which", [
  "other_app_frame", "other_app_guest", "owner_login", "garbage", "agent_key", "no_token",
])
def test_only_this_apps_frame_or_guest_bearer_is_accepted(live, auth, owner_token, which):
  app = _app(live, auth, "Target app")
  other = _app(live, auth, "Other app")
  with SessionLocal() as db:
    row = db.query(models.Owner).one()
    agent_key = token_auth.create_app_agent_token(
      app["id"], row.username, row.token_epoch,
      app_nonce=db.get(models.App, app["id"]).token_nonce, consent=None,
      chat_id="c", run_id="r", grant={"agent_role": "worker", "agent_tools": []},
    )
  token = {
    "other_app_frame": _frame_token(live, auth, other["id"]),
    "other_app_guest": _guest_token(live, other),
    "owner_login": owner_token,
    "garbage": "not-a-token",
    "agent_key": agent_key,
    "no_token": "",
  }[which]
  socket = _connect(live, app["id"], "lobby", token, public=True)
  assert _closed_with(socket) == CLOSE_UNAUTHORIZED


def test_a_guest_token_from_before_publication_stopped_is_refused(live, auth):
  app = _app(live, auth)
  token = _guest_token(live, app)
  assert live.delete(f"/api/apps/{app['id']}/hosted-publication", headers=auth).status_code == 200
  socket = _connect(live, app["id"], "lobby", token, public=True)
  assert _closed_with(socket) == CLOSE_UNAUTHORIZED


def test_a_socket_without_a_hello_is_closed(live, auth, monkeypatch):
  monkeypatch.setattr(route, "HELLO_TIMEOUT_S", 0.05)
  app = _app(live, auth, publish=False)
  with live.websocket_connect(f"/api/apps/{app['id']}/live/lobby") as socket:
    assert _closed_with(socket) == CLOSE_UNAUTHORIZED
  with live.websocket_connect(f"/api/apps/{app['id']}/live/lobby") as socket:
    socket.send_json({"t": "send", "token": _frame_token(live, auth, app["id"])})
    assert _closed_with(socket) == CLOSE_UNAUTHORIZED


# -- revocation ---------------------------------------------------------------


def test_stopping_publication_closes_connected_guests_but_not_the_owner(live, auth, monkeypatch):
  monkeypatch.setattr(route, "RECHECK_S", 0.05)
  app = _app(live, auth)
  host = _connect(live, app["id"], "lobby", _frame_token(live, auth, app["id"]), public=True)
  _recv(host)
  guest = _connect(live, app["id"], "lobby", _guest_token(live, app), public=True)
  _recv(guest)
  assert live.delete(f"/api/apps/{app['id']}/hosted-publication", headers=auth).status_code == 200
  assert _closed_with(guest) == CLOSE_UNAUTHORIZED
  # The revoked guest left the room at once: the owner sees it go and keeps going.
  assert [m["role"] for m in _next(host, "presence")["members"]] == [OWNER, GUEST]
  assert [m["role"] for m in _next(host, "presence")["members"]] == [OWNER]
  host.send_json({"t": "sync"})
  assert [m["role"] for m in _next(host, "presence")["members"]] == [OWNER]
  _leave(host)


def test_an_expiring_bearer_closes_its_socket(live, auth, monkeypatch):
  monkeypatch.setattr(route, "RECHECK_S", 0.05)
  app = _app(live, auth)
  host = _connect(live, app["id"], "lobby", _frame_token(live, auth, app["id"]), public=True)
  _recv(host)
  with SessionLocal() as db:
    nonce = db.get(models.App, app["id"]).public_token_nonce
  short = token_auth.create_public_app_token(
    app["id"], nonce, expires_delta=timedelta(minutes=10),
  )
  guest = _connect(live, app["id"], "lobby", short, public=True)
  _recv(guest)

  # The bearer expires only once the guest is in: token checks then read a
  # clock past its expiry, so no real wait can race the join.
  class Later(datetime):
    @classmethod
    def now(cls, tz=None):
      return datetime.now(tz) + timedelta(minutes=11)

  monkeypatch.setattr("jwt.api_jwt.datetime", Later)
  assert _closed_with(guest) == CLOSE_UNAUTHORIZED
  _leave(host)


# -- frames -------------------------------------------------------------------


def test_the_size_limit_counts_utf8_bytes_not_characters(live, auth):
  app = _app(live, auth, publish=False)
  socket = _connect(live, app["id"], "sync", _frame_token(live, auth, app["id"]))
  _recv(socket)
  data = "€" * (live_rooms.MAX_MESSAGE_BYTES // 3 + 10)  # under the limit in characters
  assert len(json.dumps({"t": "send", "data": data}, ensure_ascii=False)) < live_rooms.MAX_MESSAGE_BYTES
  socket.send_text(json.dumps({"t": "send", "data": data}, ensure_ascii=False))
  assert _closed_with(socket) == CLOSE_TOO_LARGE


@pytest.mark.parametrize("frame", [
  b"\x00binary", "[" * 5000 + "]" * 5000, "{not json", "[1, 2]", '{"t":"send","data":NaN}',
  '{"t":"send","data":1e999}',
  # A direct message whose recipients are malformed must not fall back to
  # "everyone else".
  '{"t":"send","data":"secret","to":"member-id"}', '{"t":"send","data":"secret","to":[1]}',
])
def test_a_malformed_frame_closes_with_bad_request(live, auth, frame):
  app = _app(live, auth, publish=False)
  socket = _connect(live, app["id"], "sync", _frame_token(live, auth, app["id"]))
  _recv(socket)
  if isinstance(frame, bytes):
    socket.send_bytes(frame)
  else:
    socket.send_text(frame)
  assert _closed_with(socket) == CLOSE_BAD_REQUEST


def test_a_full_room_refuses_the_next_member(live, auth):
  app = _app(live, auth, publish=False)
  token = _frame_token(live, auth, app["id"])
  first = _connect(live, app["id"], "duel", token, max=2)
  _recv(first)
  second = _connect(live, app["id"], "duel", token)
  _recv(second)
  third = _connect(live, app["id"], "duel", token)
  assert _closed_with(third) == CLOSE_FULL
  _leave(second)
  _leave(first)


# -- the platform stack -------------------------------------------------------


def test_the_service_gateway_host_never_serves_a_live_socket(live, auth, monkeypatch):
  app = _app(live, auth, publish=False)
  monkeypatch.setenv("MOBIUS_SERVICE_GATEWAY_ORIGIN", "http://services.localhost")
  # The handshake itself is refused, not closed later.
  assert _handshake_refusal(
    live, f"/api/apps/{app['id']}/live/lobby", headers={"host": "services.localhost"},
  ) == 1008
  socket = _connect(live, app["id"], "lobby", _frame_token(live, auth, app["id"]))
  assert _recv(socket)["t"] == "welcome"  # the Möbius host still serves it
  _leave(socket)


def test_a_degraded_database_refuses_live_sockets(live, auth):
  from app import main as main_module
  from app.startup import DatabaseBootResult

  app = _app(live, auth, publish=False)
  main_module._set_database_boot_state(DatabaseBootResult(schema_gaps=("apps.x",)))
  try:
    assert _handshake_refusal(live, f"/api/apps/{app['id']}/live/lobby") == 1008
  finally:
    main_module._set_database_boot_state(DatabaseBootResult())


# -- the hub: admission and delivery ------------------------------------------


def _grant(role=OWNER, app_id=1, bearer="b"):
  return Grant(app_id=app_id, role=role, bearer=bearer, expires_at=float("inf"))


def _refused(fn) -> int:
  with pytest.raises(LiveRefusal) as refusal:
    fn()
  return refusal.value.code


def test_one_bearer_cannot_hold_more_than_its_share():
  hub = Hub()
  for n in range(live_rooms.MAX_CONNECTIONS_PER_BEARER):
    hub.join(_grant(), f"r{n}", public=False)
  assert _refused(lambda: hub.join(_grant(), "one-more", public=False)) == CLOSE_BUSY
  hub.join(_grant(bearer="another frame"), "one-more", public=False)


def test_one_apps_guests_cannot_take_other_apps_or_the_owners_connections():
  hub = Hub()
  per_app = live_rooms.MAX_CONNECTIONS_PER_APP_ROLE
  hosts = [hub.join(_grant(app_id=1, bearer=f"h{n}"), f"r{n}", public=True, max_members=16)
           for n in range(per_app)]
  for n in range(per_app):
    hub.join(_grant(GUEST, app_id=1, bearer=f"g{n}"), f"r{n}", public=True)
  assert _refused(lambda: hub.join(_grant(GUEST, app_id=1, bearer="g-next"), "r0", public=True)) == CLOSE_BUSY
  # The same app's owner, and another app, still get in.
  hub.join(_grant(app_id=2, bearer="h2"), "r0", public=True)
  hub.join(_grant(GUEST, app_id=2, bearer="g2"), "r0", public=True)
  assert len(hosts) == per_app


def test_guests_instance_wide_never_exhaust_the_owner_budget():
  hub = Hub()
  per_app = live_rooms.MAX_CONNECTIONS_PER_APP_ROLE
  apps = live_rooms.MAX_GUEST_CONNECTIONS // per_app
  for app_id in range(apps):
    for n in range(per_app // 15 + 1):
      hub.join(_grant(app_id=app_id, bearer=f"h{app_id}-{n}"), f"r{n}", public=True, max_members=16)
    for n in range(per_app):
      hub.join(_grant(GUEST, app_id=app_id, bearer=f"g{app_id}-{n}"), f"r{n // 15}", public=True)
  hub.join(_grant(app_id=apps, bearer="h-last"), "r0", public=True)
  assert _refused(lambda: hub.join(_grant(GUEST, app_id=apps, bearer="g-last"), "r0", public=True)) == CLOSE_BUSY
  hub.join(_grant(app_id=apps + 1, bearer="owner"), "private", public=False)


def test_a_slow_receiver_loses_the_oldest_frames_and_keeps_the_newest():
  async def scenario():
    hub = Hub()
    sender = hub.join(_grant(bearer="s"), "room", public=False)
    receiver = hub.join(_grant(bearer="r"), "room", public=False)
    await receiver.next_frame()  # welcome
    payload = "x" * 8000
    count = live_rooms.OUTBOX_BYTES // 8000 * 2
    for n in range(count):
      hub.relay(sender, {"n": n, "pad": payload}, None)
    received = []
    while receiver._frames:
      received.append(json.loads(await receiver.next_frame())["data"]["n"])
    assert received[-1] == count - 1 and received[0] > 0
    assert received == sorted(received) and receiver.dropped == count - len(received)
  asyncio.run(scenario())


def test_presence_is_coalesced_to_the_latest_roster():
  async def scenario():
    hub = Hub()
    watcher = hub.join(_grant(bearer="w"), "room", public=False)
    await watcher.next_frame()  # welcome
    members = [hub.join(_grant(bearer=f"m{n}"), "room", public=False) for n in range(5)]
    hub.leave(members[0])
    roster = json.loads(await watcher.next_frame())
    assert roster["t"] == "presence"
    assert [m["id"] for m in roster["members"]] == [watcher.id] + [m.id for m in members[1:]]
    assert not watcher._frames and not watcher._roster_due
  asyncio.run(scenario())


def test_a_relayed_frame_over_the_byte_limit_is_refused():
  hub = Hub()
  sender = hub.join(_grant(bearer="s"), "room", public=False)
  # Re-serializing can grow JSON (1e5 -> 100000.0); the relayed size is what counts.
  data = [1e5] * (live_rooms.MAX_MESSAGE_BYTES // 4)
  assert _refused(lambda: hub.relay(sender, data, None)) == CLOSE_TOO_LARGE
