# backend/tests/test_preauth_body_limits.py
"""An anonymous caller must not make the server buffer or parse a big body.

FastAPI reads and parses the body of a Pydantic route before it runs the
route's login dependency, so the size limit has to hold before the route.
"""
import io
import json

import pytest

_JSON = {"content-type": "application/json"}
_FIVE_MIB = b'{"content":"' + b"a" * (5 * 1024 * 1024) + b'"}'
_BIG = 1024 * 1024


@pytest.fixture
def big_json_parses(monkeypatch):
  """Records every json.loads call that is handed a body over 1 MiB."""
  parsed: list[int] = []
  real = json.loads

  def spy(value, *args, **kwargs):
    if isinstance(value, (bytes, str)) and len(value) > _BIG:
      parsed.append(len(value))
    return real(value, *args, **kwargs)

  monkeypatch.setattr(json, "loads", spy)
  return parsed


def test_unauthenticated_large_json_is_refused_without_parsing(client, chat, big_json_parses):
  res = client.post(f"/api/chats/{chat.id}/messages", content=_FIVE_MIB, headers=_JSON)

  assert res.status_code in (401, 413), res.text
  assert big_json_parses == []


def test_a_garbage_token_does_not_unlock_a_large_json_body(client, chat, big_json_parses):
  res = client.post(
    f"/api/chats/{chat.id}/messages", content=_FIVE_MIB,
    headers={**_JSON, "Authorization": "Bearer not-a-real-token"},
  )

  assert res.status_code in (401, 413), res.text
  assert big_json_parses == []


def test_unauthenticated_large_upload_is_refused(client, chat):
  files = [("files", ("big.bin", io.BytesIO(b"x" * (5 * 1024 * 1024)), "application/octet-stream"))]

  res = client.post(f"/api/chats/{chat.id}/uploads", files=files)

  assert res.status_code in (401, 413), res.text


def test_a_route_with_no_big_body_need_stops_at_one_mib_even_when_signed_in(client, chat, auth):
  # A goal carries a few short fields, so 2 MiB of JSON is never an honest call.
  body = b'{"objective":"' + b"a" * (2 * 1024 * 1024) + b'"}'

  res = client.post(f"/api/chats/{chat.id}/goal", content=body, headers={**auth, **_JSON})

  assert res.status_code == 413, res.text


def test_a_signed_in_user_still_sends_a_large_chat_message(client, chat, auth, big_json_parses):
  # Owner messages are deliberately uncapped by the schema, so a pasted log of a
  # few MiB must still reach the route (which answers about the chat, not size).
  res = client.post(f"/api/chats/{chat.id}/messages", content=_FIVE_MIB, headers={**auth, **_JSON})

  assert res.status_code != 413, res.text
  assert res.status_code != 401, res.text
  assert big_json_parses, "the signed-in body should have reached the route"


@pytest.mark.parametrize(
  ("method", "path", "size"),
  [
    ("POST", "/api/auth/setup", 900 * 1024),
    ("POST", "/api/auth/token", 900 * 1024),
    ("POST", "/api/connect/offers/inbox", 900 * 1024),
    ("POST", "/api/connect/offers/check", 900 * 1024),
    ("POST", "/api/project-invites/inbox", 900 * 1024),
    ("POST", "/api/client-error", 900 * 1024),
    ("POST", "/api/client-signal", 900 * 1024),
    # Public writes carry their own 64 KB value cap.
    ("PUT", "/api/public-storage/notes/a.json", 60 * 1024),
  ],
)
def test_public_routes_still_take_an_anonymous_body_under_one_mib(client, method, path, size):
  """Anonymous routes never need more than the default, so they are not refused for size."""
  body = b'{"x":"' + b"a" * size + b'"}'

  res = client.request(method, path, content=body, headers=_JSON)

  assert res.status_code != 413, res.text
