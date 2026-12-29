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


@pytest.mark.parametrize(
  ("method", "path"),
  [("POST", "/api/connect/output"), ("POST", "/api/connect/result"), ("PUT", "/api/fs/write?path=a.txt")],
)
def test_a_made_up_token_never_gets_a_large_body_read(client, method, path, big_json_parses):
  """These routes take a big body, so they check the caller before they read it."""
  def body():
    yield b"["
    pytest.fail("the body was read before the token was checked")

  res = client.request(method, path, content=body(), headers={**_JSON, "Authorization": "Bearer made-up"})

  assert res.status_code == 401, res.text
  assert big_json_parses == []


def test_a_refused_body_is_not_sent_back(client):
  """Encoding the refused body again was most of what a bad request cost."""
  res = client.post("/api/auth/setup", json={"username": ["a" * 1000] * 500})

  assert res.status_code == 422
  assert len(res.content) < 2000, res.text[:300]
  assert all(set(error) >= {"type", "loc", "msg"} for error in res.json()["detail"])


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


def test_a_signed_in_large_message_to_the_slash_form_is_not_refused_for_size(client, chat, auth):
  # This app's /api catch-all answers an unknown slash form 404 (as on main);
  # the size limit must not turn that into a 413. The redirect itself is
  # covered with a plain FastAPI router in test_request_body_limits.py.
  res = client.post(
    f"/api/chats/{chat.id}/messages/", content=_FIVE_MIB, headers={**auth, **_JSON},
    follow_redirects=False,
  )

  assert res.status_code == 404, res.text


def test_an_unrelated_slash_path_still_stops_at_one_mib(client, chat, auth):
  res = client.post(
    f"/api/chats/{chat.id}/goal/", content=_FIVE_MIB, headers={**auth, **_JSON},
    follow_redirects=False,
  )

  assert res.status_code == 413, res.text


def _chunks(total: int):
  for _ in range(total // (256 * 1024)):
    yield b"x" * (256 * 1024)


def test_a_streamed_body_over_the_limit_gets_413_and_the_same_message_as_a_declared_one(client, chat, auth):
  declared = client.post(
    f"/api/chats/{chat.id}/goal", content=b"x" * (2 * 1024 * 1024), headers={**auth, **_JSON},
  )
  # A generator has no Content-Length, so it is sent chunked.
  streamed = client.post(
    f"/api/chats/{chat.id}/goal", content=_chunks(2 * 1024 * 1024), headers={**auth, **_JSON},
  )

  assert (declared.status_code, streamed.status_code) == (413, 413), streamed.text
  assert streamed.json() == declared.json() == {"detail": "Request body too large."}


@pytest.mark.parametrize(
  "path",
  ["/api/apps/7/service/x", "/api/services/notes/x", "/api/app-services/notes/x"],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_app_service_routes_take_a_two_mib_body_on_get_and_post(client, auth, method, path):
  # The service enforces its own reviewed ceiling; the outer cap must not cut it.
  res = client.request(method, path, content=b"x" * (2 * 1024 * 1024), headers=auth)

  assert res.status_code != 413, res.text
