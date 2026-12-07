"""Bounds on one outside-channel send and on the channel limit.

A send reads only the response status, never the remote body, and its HTTP
exchange has a total deadline (name resolution stays outside it). The channel
limit is one admission under the owner fence. Every exchange here is a mock
transport: nothing leaves the test process.
"""

import asyncio
import time

import httpx
import pytest

from app import models, notification_channels as channels
from app.database import SessionLocal
from app.routes import channels as channel_routes

PINNED = ("https://203.0.113.8/hook", "notify.example", "notify.example")


def _capture_clients(monkeypatch, handler):
  """Route the shared pinned client through a mock transport, keeping its settings."""
  original = channels.pinned_client
  clients = []

  def client(**kwargs):
    made = original(transport=httpx.MockTransport(handler), **kwargs)
    clients.append(made)
    return made

  monkeypatch.setattr(channels, "pinned_client", client)
  monkeypatch.setattr(channels, "validate_url_safe", lambda _url: PINNED)
  return clients


@pytest.mark.parametrize("status", [204, 302])
def test_a_send_checks_the_status_without_reading_the_remote_body(monkeypatch, status):
  requests, streams = [], []

  class NeverRead(httpx.AsyncByteStream):
    closed = False

    async def __aiter__(self):
      raise AssertionError("remote response body was read")
      yield b""

    async def aclose(self):
      self.closed = True

  def handler(request):
    requests.append(request)
    streams.append(NeverRead())
    return httpx.Response(status, stream=streams[-1], headers={"Location": "https://other.example/"})

  clients = _capture_clients(monkeypatch, handler)
  if status == 302:
    with pytest.raises(channels._DeliveryError, match="302"):
      channels._post("https://notify.example/hook", {"title": "t"})
  else:
    channels._post("https://notify.example/hook", {"title": "t"})

  assert len(requests) == 1 and streams[0].closed
  # The SSRF pinning, no-redirect and no-cookie guarantees are unchanged.
  assert requests[0].url.host == "203.0.113.8"
  assert requests[0].headers["Host"] == "notify.example"
  assert requests[0].extensions["sni_hostname"] == "notify.example"
  assert clients[0].follow_redirects is False
  assert clients[0].cookies.jar._policy.allowed_domains() == ()


def test_a_service_that_never_finishes_answering_is_cut_off_at_the_deadline(monkeypatch):
  async def stalls(_request):
    # Like a server dripping header bytes: every step makes progress, so only
    # a deadline over the whole exchange ends it. Bounded so a regression
    # fails on the elapsed time instead of hanging the suite.
    await asyncio.sleep(5)
    return httpx.Response(204)

  _capture_clients(monkeypatch, stalls)
  monkeypatch.setattr(channels, "_SEND_DEADLINE", 0.05)
  target = channels.Target(
    id="c" * 8, kind="webhook", url_encrypted=channels.encrypt_url("https://notify.example/hook"),
    include_body=False,
  )
  message = channels.Message(
    title="t", body=None, url="https://mobius.test/shell/", notification_id="n1",
    source_type="system", source_id=None,
  )

  started = time.monotonic()
  assert channels.deliver(target, message) == "The service didn't answer in time."
  assert time.monotonic() - started < 2
  # No loop or client is left behind: the next send starts and ends the same way.
  assert channels.deliver(target, message) == "The service didn't answer in time."


def test_two_requests_racing_for_the_last_channel_slot_admit_exactly_one(
  client, auth, db, monkeypatch,
):
  """Deterministic interleaving: the winner commits between the loser's validation and count."""
  monkeypatch.setattr(channels, "validate_url_safe", lambda url: (url, "host", "host"))
  for i in range(channel_routes._MAX_CHANNELS - 1):
    response = client.post("/api/channels", headers=auth, json={
      "url": f"https://hooks.slack.com/services/T{i}/B{i}/slotsecret{i}",
    })
    assert response.status_code == 201, response.text
  raced = []
  real_fence = channel_routes.fence_owner

  def another_request_wins_first(session, owner_id):
    if not raced:
      raced.append(True)
      with SessionLocal() as other:
        won = channel_routes.create_channel(
          channel_routes.ChannelCreate(url="https://hooks.slack.com/services/TW/BW/winnersecret"),
          other.query(models.Owner).one(), other,
        )
        assert won["id"]
    real_fence(session, owner_id)

  monkeypatch.setattr(channel_routes, "fence_owner", another_request_wins_first)
  response = client.post("/api/channels", headers=auth, json={
    "url": "https://hooks.slack.com/services/TL/BL/losersecret",
  })

  assert raced == [True]
  assert response.status_code == 409
  assert response.json()["detail"] == f"Up to {channel_routes._MAX_CHANNELS} channels can be added."
  db.expire_all()
  assert db.query(models.NotificationChannel).count() == channel_routes._MAX_CHANNELS
