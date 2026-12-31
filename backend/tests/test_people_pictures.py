"""People's pictures in a shared chat: found through the directory, only for
people in the chat, and answered by a guest's own Möbius rather than the host."""
import asyncio

import httpx
import pytest

from app import federation_transport, frame_relay, models, people_pictures
from app.routes import chat_invites, identity
from app.timeutil import now_naive_utc
from tests.test_shared_chat_guests import _directory, guest  # noqa: F401

PNG = b"\x89PNG picture"


@pytest.fixture(autouse=True)
def published(monkeypatch):
  """What each host publishes, and every address asked."""
  people_pictures._pictures.clear()
  answers, asked = {"alice.example": (200, "image/png", PNG)}, []

  async def hosts(_db, _owner_id, handle):
    return {"alice": ["alice.example"], "olivia": ["olivia.example"]}.get(handle, [])

  async def fetch(_method, url, **_kwargs):
    asked.append(url)
    status, kind, body = answers.get(httpx.URL(url).host, (404, "application/json", b"{}"))
    return httpx.Response(status, headers={"content-type": kind}, content=body)

  monkeypatch.setattr(identity, "resolve_handle_hosts", hosts)
  monkeypatch.setattr(federation_transport, "federation_request", fetch)
  yield {"answers": answers, "asked": asked}
  people_pictures._pictures.clear()


def _picture(client, headers, chat_id, handle):
  return client.get(f"/api/chats/{chat_id}/people/{handle}/picture", headers=headers)


def test_the_owner_and_a_guest_see_the_pictures_of_people_in_the_chat(client, auth, chat, guest, published):
  for headers in (auth, guest["headers"]):
    shown = _picture(client, headers, chat.id, "@Alice")
    assert (shown.status_code, shown.content, shown.headers["content-type"]) == (200, PNG, "image/png")
    assert shown.headers["x-content-type-options"] == "nosniff"
  assert len(published["asked"]) == 1, "one look answers everyone"
  assert _picture(client, guest["headers"], chat.id, "olivia").status_code == 404  # publishes none
  asked = len(published["asked"])
  assert _picture(client, guest["headers"], chat.id, "someone-else").status_code == 404
  assert _picture(client, guest["headers"], "another-chat", "alice").status_code in (403, 404)
  assert len(published["asked"]) == asked, "nobody outside the chat is looked up"


@pytest.mark.parametrize("answer", [
  (200, "image/svg+xml", b"<svg onload=x>"), (200, "text/html", b"<p>"), (500, "image/png", PNG),
])
def test_only_a_picture_a_browser_draws_as_one_is_passed_on(client, auth, published, answer):
  published["answers"]["alice.example"] = answer
  assert client.get("/api/identity/handles/alice/picture", headers=auth).status_code == 404


def test_a_picture_already_seen_outlives_a_host_that_stops_answering(published):
  shown = asyncio.run(people_pictures.picture_response(1, "alice"))
  assert shown.body == PNG
  people_pictures._pictures["alice"] = (0.0, *people_pictures._pictures["alice"][1:])
  published["answers"]["alice.example"] = (502, "text/html", b"")
  assert asyncio.run(people_pictures.picture_response(1, "alice")).body == PNG


def test_a_received_chats_pictures_never_go_through_its_host(client, auth, db, published, monkeypatch):
  async def forward(*_args, **_kwargs):
    raise AssertionError("asked the host")

  monkeypatch.setattr(frame_relay, "forward", forward)
  now = now_naive_utc()
  row = models.ReceivedChatInvite(
    id="received-1", delivery_key="d" * 64, from_handle="@alice", from_host="host.example", chat_title="Trip",
    received_at=now, expires_at=now, status="accepted", remote_chat_id="far-chat",
  )
  db.add(row)
  db.commit()
  key, _ = frame_relay.relay_key(chat_invites.RELAY_PURPOSE, row.id)
  root = f"/api/chat-invites/{row.id}/{key}/chats"
  assert client.get(f"{root}/far-chat/people/alice/picture").content == PNG
  assert client.get(f"{root}/other-chat/people/alice/picture").status_code == 403
