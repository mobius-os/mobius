# backend/tests/test_request_body_limits.py
"""The per-path request-body limits and the middleware that enforces them."""
import asyncio
import json
import re

import pytest

from app import request_body_limits as limits
from app.main import _BodySizeLimitMiddleware, app as fastapi_app

MIB = limits.MIB
GOOD = "Bearer good-token"


@pytest.fixture(autouse=True)
def only_good_token_is_signed(monkeypatch):
  monkeypatch.setattr(
    limits.auth, "decode_access_token",
    lambda token: {"sub": "test"} if token == "good-token" else None,
  )


def _cap(method: str, path: str, authorization: str | None = GOOD, declared: int | None = 30 * MIB):
  return limits.body_limit(method, path, authorization, declared)


# Every route that honestly receives a body over 1 MiB, with the cap it keeps.
# The caps are the routes' old limit (the 64 MiB backstop) unless noted.
LARGE_BODY_ROUTES = [
  ("POST", "/api/chats/c1/uploads", 64 * MIB),
  ("POST", "/api/chats/c1/messages", 64 * MIB),
  ("PATCH", "/api/chats/c1/pending/m1", 64 * MIB),
  ("POST", "/api/chats/c1/input-requests/answers", 64 * MIB),
  ("POST", "/api/chats/c1/question-answers", 64 * MIB),
  ("POST", "/api/chats", 64 * MIB),
  ("PUT", "/api/chats/c1", 64 * MIB),
  ("POST", "/api/app-chats/start", 64 * MIB),
  ("POST", "/api/delegations", 64 * MIB),
  ("POST", "/api/delegations/d1/messages", 64 * MIB),
  ("POST", "/api/delegations/d1/questions", 64 * MIB),
  ("POST", "/api/agent-coordination/messages", 64 * MIB),
  ("POST", "/api/agent/app-tools/call", 64 * MIB),
  ("POST", "/api/connect/hosts/h1/exec", 64 * MIB),
  ("PUT", "/api/apps/7/store-listing", 64 * MIB),
  ("PUT", "/api/projects/p1/file", 64 * MIB),
  ("PUT", "/api/apps/7/source/file", 64 * MIB),
  ("POST", "/api/projects/p1/changeset", 64 * MIB),
  ("POST", "/api/shared-folders/f1/commands", 64 * MIB),
  ("POST", "/api/shared-folders/responses", 64 * MIB),
  ("POST", "/api/screen-control/sessions/s1/responses", 64 * MIB),
  ("POST", "/api/identity/avatar", 8 * MIB),
  ("POST", "/api/community/editorial/assets", 2 * MIB),
  ("POST", "/api/location/batch", 2 * MIB),
  ("POST", "/api/github/review-runs/r1/outcomes", 2 * MIB),
  ("POST", "/api/github/contributions/7/review-runs/r1/repairs", 2 * MIB),
  ("POST", "/api/connect/output", 64 * MIB),
  ("POST", "/api/connect/result", 64 * MIB),
  ("PUT", "/api/storage/apps/7/data/file.bin", 64 * MIB),
  ("PUT", "/api/storage/shared/data/file.bin", 64 * MIB),
  ("PUT", "/api/fs/write", 64 * MIB),
  ("PUT", "/api/projects/p1/file-bytes", 64 * MIB),
  ("PUT", "/api/projects/p1/versions/abc", 64 * MIB),
  ("PUT", "/api/apps/7/source/file-bytes", 64 * MIB),
  ("PUT", "/api/apps/7/icon", 64 * MIB),
  ("POST", "/api/keys/use/openai/api.openai.com/v1/responses", 64 * MIB),
  ("POST", "/api/connectors/c1/broker", 64 * MIB),
  ("POST", "/api/app-services/notes/upload", 64 * MIB),
  ("PUT", "/api/services/notes/upload", 64 * MIB),
  ("POST", "/api/apps/7/service/upload", 64 * MIB),
  ("POST", "/services/notes/upload", 64 * MIB),
  ("POST", "/api/agent-gateway/v1/responses", 64 * MIB),
  ("POST", "/api/agent-relay/t1/v1/responses", 64 * MIB),
  ("POST", "/api/model-relay/p1/v1/messages", 64 * MIB),
  ("POST", "/api/remote-projects/i1/chats", 64 * MIB),
  ("PUT", "/api/remote-projects/i1", 64 * MIB),
  ("POST", "/api/remote-project-chats/i1/k1/chats", 64 * MIB),
]


@pytest.mark.parametrize(("method", "path", "expected"), LARGE_BODY_ROUTES)
def test_a_route_with_a_real_big_body_keeps_its_limit(method, path, expected):
  assert _cap(method, path) == limits.BodyLimit(expected)


@pytest.mark.parametrize(
  ("method", "path"),
  [
    ("POST", "/api/auth/token"),
    ("POST", "/api/auth/setup"),
    ("POST", "/api/connect/offers/inbox"),
    ("POST", "/api/connect/pair"),
    ("PUT", "/api/public-storage/notes/a.json"),
    ("PUT", "/api/public-apps/7/storage/a.json"),
    ("POST", "/api/client-error"),
    ("POST", "/api/chats/c1/goal"),
    ("PATCH", "/api/chats/c1"),
    ("PUT", "/api/chats/pinned-order"),
    ("POST", "/api/storage/apps/7/move"),
    ("POST", "/api/agent-relay/ticket"),
    ("POST", "/api/remote-project-chats/i1/relay"),
    ("POST", "/api/keys/requests"),
    ("POST", "/api/anything-not-listed"),
  ],
)
def test_every_other_path_stops_at_one_mib_even_when_signed_in(method, path):
  assert _cap(method, path) == limits.BodyLimit(limits.DEFAULT_BODY_BYTES)


@pytest.mark.parametrize("authorization", [None, "", "Bearer ", "Bearer nope", "Basic good-token", "good-token"])
def test_a_signed_out_caller_gets_the_default_on_a_parsed_route(authorization):
  assert _cap("POST", "/api/chats/c1/messages", authorization) == limits.BodyLimit(
    limits.DEFAULT_BODY_BYTES, signed_out=True,
  )


def test_a_small_body_needs_no_login_to_be_read_by_the_route():
  # The route then answers 401 itself, as it always did.
  assert _cap("POST", "/api/chats/c1/messages", None, declared=2048) == limits.BodyLimit(64 * MIB)


def test_raw_body_routes_and_public_services_do_not_ask_for_a_login():
  # They read their own body after login (or serve anonymous visitors), with
  # their own cap; the limit here is only the outer ceiling.
  assert _cap("POST", "/api/app-services/notes/x", None) == limits.BodyLimit(64 * MIB)
  assert _cap("PUT", "/api/storage/apps/7/a.bin", None) == limits.BodyLimit(64 * MIB)
  assert _cap("POST", "/api/connect/result", "Bearer any-host-token") == limits.BodyLimit(64 * MIB)


@pytest.mark.parametrize(
  ("method", "path"),
  [
    ("POST", "/api/chats/c1/messages/"),
    ("POST", "/api/chats/c1/uploads/"),
    ("POST", "/api/chats/"),
    ("PUT", "/api/chats/c1/"),
  ],
)
def test_the_slash_form_of_a_big_route_gets_the_big_limit_so_the_router_can_redirect(method, path):
  # FastAPI redirects it to the canonical route AFTER this limit is chosen.
  assert _cap(method, path) == limits.BodyLimit(64 * MIB)
  assert _cap(method, path, None).signed_out


@pytest.mark.parametrize(
  ("method", "path"),
  [
    ("POST", "/api/chats/c1/goal/"),
    ("POST", "/api/chats/c1/messages/extra"),
    ("POST", "/api/chats/c1/messages//"),
    ("POST", "/api/chats/pinned-order/"),
    ("PUT", "/api/chats/pinned-order/"),
    ("POST", "/api/chats/c1/messagesx"),
    ("POST", "/api/identity/avatars"),
  ],
)
def test_only_the_exact_slash_twin_of_a_big_route_gets_its_limit(method, path):
  assert _cap(method, path) == limits.BodyLimit(limits.DEFAULT_BODY_BYTES)


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
@pytest.mark.parametrize(
  "path",
  ["/api/apps/7/service/x/y", "/api/services/notes/x", "/api/app-services/notes/x"],
)
def test_app_services_keep_their_outer_cap_for_a_body_on_any_method(method, path):
  # A service may declare a GET request ceiling, so the outer cap must not cut it.
  assert _cap(method, path, None) == limits.BodyLimit(64 * MIB)


@pytest.mark.parametrize("path", ["/api/chats/c1/messages", "/api/chats/c1/goal", "/api/auth/token"])
def test_a_get_to_a_route_that_reads_no_body_stops_at_the_default(path):
  assert _cap("GET", path, None) == limits.BodyLimit(limits.DEFAULT_BODY_BYTES)


def test_no_limit_rule_exceeds_the_global_ceiling():
  assert all(rule.max_bytes <= limits.LARGEST_BODY_BYTES for rule in limits.BODY_RULES)
  assert limits.LARGEST_BODY_BYTES == 64 * MIB


# --- the table matches the app, in both directions ---------------------------

# The shared-chat relay's upload is one suffix of its catch-all ``{path}``
# route, which OpenAPI shows only as ``/api/chat-invites/x1/x1/x1``.
_HIDDEN_FROM_OPENAPI = {r"^/api/model-relay/", r"^/api/chat-invites/[^/]+/[^/]+/chats/[^/]+/uploads$"}


def _concrete(path: str) -> str:
  return re.sub(r"\{[^}]+\}", "x1", path)


def _openapi_requests() -> list[tuple[str, str]]:
  spec = fastapi_app.openapi()
  return [
    (method.upper(), _concrete(path))
    for path, operations in spec["paths"].items() for method in operations
    if method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
  ]


def test_every_rule_matches_a_real_route():
  requests = _openapi_requests()
  stale = [
    rule.pattern.pattern for rule in limits.BODY_RULES
    if not any(
      rule.pattern.match(path) and (rule.methods is None or method in rule.methods)
      for method, path in requests
    ) and rule.pattern.pattern not in _HIDDEN_FROM_OPENAPI
  ]
  assert stale == []


_BYTES_PER_UNBOUNDED_FIELD = 40  # a short key and value: the smallest an honest field takes


def _declared_size(schema: dict, components: dict, seen: frozenset = frozenset()) -> int:
  """The most JSON the schema's own bounds allow (0 where it sets none).

  Strings count their maxLength, lists their maxItems times an item, objects the
  sum of their fields. Fields with no bound count a small honest minimum, so a
  list of 5000 fixes is seen as big while an unbounded string is left to review.
  """
  if "$ref" in schema:
    name = schema["$ref"].rsplit("/", 1)[-1]
    return 0 if name in seen else _declared_size(components[name], components, seen | {name})
  branches = [_declared_size(s, components, seen) for key in ("anyOf", "oneOf", "allOf") for s in schema.get(key, [])]
  kind = schema.get("type")
  if kind == "string":
    branches.append(schema.get("maxLength", 0))
  elif kind == "array" and "maxItems" in schema:
    item = _declared_size(schema.get("items") or {}, components, seen)
    branches.append(schema["maxItems"] * max(item, _BYTES_PER_UNBOUNDED_FIELD))
  elif kind == "object":
    fields = [_declared_size(s, components, seen) for s in (schema.get("properties") or {}).values()]
    branches.append(sum(max(size, _BYTES_PER_UNBOUNDED_FIELD) for size in fields))
  return max(branches, default=0)


def test_no_route_parses_a_big_body_before_its_login():
  """A path whose big limit needs no login must read its own body: FastAPI
  parses a declared one before the route can check who is calling."""
  parsed_for_anyone = [
    f"{method.upper()} {path}"
    for path, operations in fastapi_app.openapi()["paths"].items()
    for method, operation in operations.items()
    if operation.get("requestBody")
    and _cap(method.upper(), _concrete(path), "Bearer made-up").max_bytes > limits.DEFAULT_BODY_BYTES
  ]
  assert parsed_for_anyone == []


def test_no_route_schema_declares_a_body_bigger_than_its_path_may_send():
  """A new route whose body model allows a big body needs a rule above."""
  spec = fastapi_app.openapi()
  components = spec["components"]["schemas"]
  too_small = []
  for path, operations in spec["paths"].items():
    for method, operation in operations.items():
      for media in (operation.get("requestBody") or {}).get("content", {}).values():
        declared = min(_declared_size(media.get("schema") or {}, components), limits.LARGEST_BODY_BYTES)
        allowed = _cap(method.upper(), _concrete(path)).max_bytes
        if declared > allowed:
          too_small.append(f"{method.upper()} {path}: schema allows {declared} bytes, path allows {allowed}")
  assert too_small == []


# --- the middleware ----------------------------------------------------------


def test_a_signed_in_big_body_to_the_slash_form_follows_the_routers_redirect():
  # A plain FastAPI router: its redirect_slashes answer comes AFTER the limit
  # is chosen, so the slash form must not be refused for size first.
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  plain = FastAPI()

  @plain.post("/api/chats/{chat_id}/messages")
  def message(chat_id: str):
    return {"ok": True}

  @plain.post("/api/chats/{chat_id}/goal")
  def goal(chat_id: str):
    return {"ok": True}

  plain.add_middleware(_BodySizeLimitMiddleware)
  http = TestClient(plain)
  body = b"x" * (2 * MIB)
  headers = {"authorization": GOOD}

  message_slash = http.post("/api/chats/c1/messages/", content=body, headers=headers, follow_redirects=False)
  goal_slash = http.post("/api/chats/c1/goal/", content=body, headers=headers, follow_redirects=False)

  assert (message_slash.status_code, goal_slash.status_code) == (307, 413)


class _Probe:
  """An ASGI app that records how much of the body it was given."""

  def __init__(self):
    self.called = False
    self.received = 0
    self.disconnected = False

  async def __call__(self, scope, receive, send):
    self.called = True
    while True:
      message = await receive()
      if message["type"] == "http.disconnect":
        self.disconnected = True
        break
      self.received += len(message.get("body", b""))
      if not message.get("more_body"):
        break
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _drive(method, path, headers, chunks):
  probe = _Probe()
  sent: list[dict] = []
  feed = iter(enumerate(chunks))

  async def receive():
    step = next(feed, None)
    if step is None:
      return {"type": "http.disconnect"}
    index, chunk = step
    return {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}

  async def send(message):
    sent.append(message)

  scope = {
    "type": "http", "method": method, "path": path,
    "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
  }
  asyncio.run(_BodySizeLimitMiddleware(probe)(scope, receive, send))
  status = next(m["status"] for m in sent if m["type"] == "http.response.start")
  body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
  return probe, status, body


def test_a_declared_big_body_without_a_login_is_refused_with_401_before_it_is_read():
  probe, status, _ = _drive(
    "POST", "/api/chats/c1/messages", {"content-length": str(5 * MIB)}, [b"x" * MIB],
  )

  assert (status, probe.called) == (401, False)


def test_a_declared_big_body_with_a_garbage_token_is_refused_with_401():
  probe, status, _ = _drive(
    "POST", "/api/chats/c1/messages",
    {"content-length": str(5 * MIB), "authorization": "Bearer nope"}, [b"x"],
  )

  assert (status, probe.called) == (401, False)


_TOO_LARGE = {"detail": "Request body too large."}


def test_a_declared_body_over_the_default_on_an_ordinary_route_is_refused_with_413():
  probe, status, body = _drive(
    "POST", "/api/chats/c1/goal",
    {"content-length": str(2 * MIB), "authorization": GOOD}, [b"x"],
  )

  assert (status, probe.called, json.loads(body)) == (413, False, _TOO_LARGE)


def test_a_streamed_body_over_the_default_gets_the_same_413_as_a_declared_one():
  # The probe answers a disconnect with 200 (a real app answers 400); the client
  # must get the size error either way.
  chunks = [b"x" * (MIB // 2)] * 4
  probe, status, body = _drive("POST", "/api/chats/c1/goal", {"authorization": GOOD}, chunks)

  assert (status, probe.disconnected, json.loads(body)) == (413, True, _TOO_LARGE)


def test_a_signed_in_big_upload_reaches_the_route():
  probe, status, _ = _drive(
    "POST", "/api/chats/c1/uploads",
    {"content-length": str(MIB + 10), "authorization": GOOD}, [b"x" * (MIB + 10)],
  )

  assert (status, probe.called, probe.received) == (200, True, MIB + 10)


def test_a_chunked_body_with_no_login_is_cut_off_at_the_default_with_401():
  chunks = [b"x" * (MIB // 2)] * 8
  probe, status, _ = _drive("POST", "/api/chats/c1/messages", {}, chunks)

  assert (status, probe.disconnected) == (401, True)
  assert probe.received <= limits.DEFAULT_BODY_BYTES


def test_an_app_that_raises_on_the_disconnect_still_gets_the_413_reported():
  async def raising(scope, receive, send):
    while (await receive())["type"] != "http.disconnect":
      pass
    raise RuntimeError("client went away")

  sent: list[dict] = []
  feed = iter([{"type": "http.request", "body": b"x" * (2 * MIB), "more_body": False}])

  async def send(message):
    sent.append(message)

  scope = {"type": "http", "method": "POST", "path": "/api/chats/c1/goal",
           "headers": [(b"authorization", GOOD.encode())]}
  asyncio.run(_BodySizeLimitMiddleware(raising)(scope, lambda: _next(feed), send))

  assert sent[0]["status"] == 413


async def _next(feed):
  return next(feed, {"type": "http.disconnect"})


def test_a_chunked_signed_in_body_is_read_to_its_larger_limit():
  chunks = [b"x" * (MIB // 2)] * 8
  probe, status, _ = _drive("POST", "/api/chats/c1/messages", {"authorization": GOOD}, chunks)

  assert (status, probe.disconnected, probe.received) == (200, False, 4 * MIB)


def test_a_body_that_fits_the_default_passes_everywhere():
  probe, status, _ = _drive(
    "POST", "/api/auth/token", {"content-length": "512"}, [b"x" * 512],
  )

  assert (status, probe.called, probe.received) == (200, True, 512)
